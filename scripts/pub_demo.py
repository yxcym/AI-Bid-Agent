#!/usr/bin/env python3
"""公网演示实例一键初始化、检查、部署与回退（跨平台 Python 脚本，不入镜像也可在宿主机直接跑）。

设计原则（对齐 docs/安全边界与门禁.md「先装锁、再开门」）：
1) 独立 compose 项目名 bidagent-pubdemo + 独立命名卷，绝不碰正式 compose 项目与 ./data、./output；
2) app 只挂 deploy/pub-demo-secrets.yaml（默认 {}），物理不含正式 SMTP 密码与群 webhook；
3) up 之前强制跑 check：校验 htpasswd 口令文件、证书文件与 nginx -t 语法，锁没装好直接拒绝启动；
4) 默认只绑 127.0.0.1:18080 回环自测；上公网必须显式传 --bind 0.0.0.0 或配合 Cloudflare 隧道回源；
5) 所有临时/口令文件只落仓库 deploy/ 下已被 .gitignore 排除的位置，不往系统目录或 C 盘临时目录写。

用法示例（在仓库根目录执行）：
  python scripts/pub_demo.py init --user judge --password "你的强口令"
  python scripts/pub_demo.py check
  python scripts/pub_demo.py up --build --port 18080          # 本地回环自测（推荐）
  python scripts/pub_demo.py up --https --cert-dir deploy/certs --bind 0.0.0.0 --port 443 --http-port 80
  python scripts/pub_demo.py status
  python scripts/pub_demo.py down                              # 停容器保留演示数据（可回退，随时再 up）
  python scripts/pub_demo.py down --clean                      # 连演示专属命名卷一起清理（正式数据不动）
"""

from __future__ import annotations

import argparse
import getpass
import os
import ssl
from pathlib import Path
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
PROJECT_NAME = "bidagent-pubdemo"
DEFAULT_PORT = 18080
DEFAULT_HTTPS_PORT = 18443
DEFAULT_HTTPS_REDIRECT_PORT = 18081


def _docker_compose_base(https: bool) -> list[str]:
    files = [DEPLOY / "docker-compose.yml", DEPLOY / "docker-compose.pub-demo.yml"]
    if https:
        files.append(DEPLOY / "docker-compose.pub-demo-https.yml")
    cmd = ["docker", "compose", "-p", PROJECT_NAME]
    for f in files:
        cmd.extend(["-f", str(f)])
    return cmd


def _run(cmd: list[str], *, env: dict[str, str] | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8")
    if check and proc.returncode != 0:
        raise RuntimeError(f"命令执行失败（退出码 {proc.returncode}）：{' '.join(cmd)}\n{proc.stdout}\n{proc.stderr}")
    return proc


def _compose_env(args: argparse.Namespace) -> dict[str, str]:
    env = dict(os.environ)
    env["PUB_DEMO_BIND"] = args.bind
    env["PUB_DEMO_PORT"] = str(args.port or DEFAULT_PORT)
    env["PUB_DEMO_HTTP_BIND"] = args.bind
    env["PUB_DEMO_HTTPS_BIND"] = args.bind
    env["PUB_DEMO_HTTPS_PORT"] = str(args.port or DEFAULT_HTTPS_PORT)
    env["PUB_DEMO_HTTP_PORT"] = str(getattr(args, "http_port", None) or DEFAULT_HTTPS_REDIRECT_PORT)
    env["PUB_DEMO_CERT_DIR"] = str(Path(args.cert_dir).resolve() if getattr(args, "cert_dir", None) else (DEPLOY / "certs"))
    return env


def _ensure_demo_secrets() -> Path:
    path = DEPLOY / "pub-demo-secrets.yaml"
    if not path.exists():
        path.write_text("{}\n", encoding="utf-8")
        print(f"已创建演示专用配置 {path.name}（默认空 {{}}：不含正式推送凭据，可在其中只填 intent.llm 段）")
    return path


def check_lock_files(https: bool = False, cert_dir: Path | None = None) -> list[str]:
    """返回配置问题列表；空列表表示门锁与配置检查通过（纯函数式检查，便于单测）。"""
    errors: list[str] = []
    htpasswd = DEPLOY / "htpasswd"
    if not htpasswd.exists() or htpasswd.is_dir():
        errors.append("缺少 deploy/htpasswd 口令文件（或它是指向目录的错误挂载）。请先运行 init 生成口令。")
    else:
        text = htpasswd.read_text(encoding="utf-8", errors="replace")
        if not text.strip() or ("$2" not in text and "$apr1$" not in text):
            errors.append("deploy/htpasswd 内容不是有效的 bcrypt/apr1 哈希（可能为空文件或 PowerShell 重定向编码损坏）。")
    secrets_file = DEPLOY / "pub-demo-secrets.yaml"
    if secrets_file.exists() and secrets_file.is_dir():
        errors.append("deploy/pub-demo-secrets.yaml 是目录而非文件，请删除该空目录后重新 init。")
    dist_index = ROOT / "frontend" / "dist" / "index.html"
    if not dist_index.exists():
        errors.append("未找到 frontend/dist/index.html，请先执行 cd frontend && npm run build（或解压预构建前端包）。")
    if https:
        cert_base = cert_dir or (DEPLOY / "certs")
        for name in ("fullchain.pem", "privkey.pem"):
            p = cert_base / name
            if not p.exists() or p.is_dir() or p.stat().st_size == 0:
                errors.append(f"HTTPS 模式缺少证书文件：{p}（或为空）")
    return errors


def check_nginx_syntax(https: bool, cert_dir: Path) -> None:
    """用一次性 nginx:alpine 容器在真正起服务前验证 nginx -t（先装锁再开门）。"""
    htpasswd = DEPLOY / "htpasswd"
    inc = DEPLOY / "nginx-pub-demo-api.inc"
    conf = DEPLOY / ("nginx-pub-demo-https.conf" if https else "nginx-pub-demo.conf")
    cmd = [
        "docker", "run", "--rm",
        # 预检容器未接 compose 网络，给 upstream 名 app 一个回环映射仅供 nginx -t 解析主机名用
        "--add-host", "app:127.0.0.1",
        "--entrypoint", "nginx",
        "--mount", f"type=bind,source={htpasswd},target=/etc/nginx/htpasswd,readonly",
        "--mount", f"type=bind,source={inc},target=/etc/nginx/pub-demo-api.inc,readonly",
        "--mount", f"type=bind,source={conf},target=/etc/nginx/conf.d/default.conf,readonly",
    ]
    if https:
        cmd += ["--mount", f"type=bind,source={cert_dir},target=/etc/nginx/certs,readonly"]
    cmd += ["nginx:alpine", "-t"]
    _run(cmd)


def _probe_local_auth(port: int, timeout: float = 5.0, https: bool = False) -> int:
    """探测本机映射端口状态码（401 = Basic Auth 门锁生效；HTTPS 自签证书不校验链只验证 TLS 服务可达）。"""
    scheme = "https" if https else "http"
    req = urllib.request.Request(f"{scheme}://127.0.0.1:{port}/api/health")
    ctx = ssl._create_unverified_context() if https else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except OSError:
        return -1


def _probe_app_container_health(https: bool) -> str:
    proc = _run(_docker_compose_base(https) + ["ps", "-q", "app"], check=True)
    cid = proc.stdout.strip().splitlines()[0] if proc.stdout.strip() else ""
    if not cid:
        return "missing"
    status = subprocess.run(["docker", "inspect", "--format", "{{.State.Health.Status}}", cid], capture_output=True, text=True)
    return status.stdout.strip() or "unknown"


def cmd_init(args: argparse.Namespace) -> None:
    _run(["docker", "version", "--format", "{{.Server.Version}}"])
    _ensure_demo_secrets()
    if not (ROOT / "frontend" / "dist" / "index.html").exists():
        raise RuntimeError("frontend/dist/index.html 不存在：请先在 frontend 目录执行 npm install && npm run build")

    htpasswd = DEPLOY / "htpasswd"
    if htpasswd.exists() and not args.force:
        raise RuntimeError("deploy/htpasswd 已存在。为避免误覆盖正在使用的演示口令，确认要重置请加 --force。")

    password = args.password or os.environ.get("PUB_DEMO_PASSWORD", "")
    if not password:
        password = getpass.getpass(f"请输入演示账号 {args.user} 的访问口令（输入时不回显）: ")
    if len(password) < 6:
        raise RuntimeError("演示口令太短（至少 6 位，正式公网建议 12 位以上随机串）")

    proc = subprocess.run(
        ["docker", "run", "--rm", "httpd:2.4-alpine", "htpasswd", "-nbB", args.user, password],
        capture_output=True,
    )
    if proc.returncode != 0 or b"$2" not in proc.stdout:
        raise RuntimeError(f"htpasswd 生成失败：{proc.stderr.decode('utf-8', errors='replace')}")
    # 直接二进制写入 stdout，避免 PowerShell `>` 重定向产生 UTF-16/CRLF 导致 nginx 认证失败
    htpasswd.write_bytes(proc.stdout)
    print(f"已生成 {htpasswd}（账号 {args.user}，bcrypt 加密；该文件已被 .gitignore 排除，请勿提交）")


def cmd_check(args: argparse.Namespace) -> int:
    _ensure_demo_secrets()
    cert_dir = Path(args.cert_dir).resolve() if args.cert_dir else (DEPLOY / "certs")
    errors = check_lock_files(https=args.https, cert_dir=cert_dir)
    if errors:
        for e in errors:
            print(f"[检查未通过] {e}", file=sys.stderr)
        return 1
    check_nginx_syntax(args.https, cert_dir)
    print("[检查通过] htpasswd、前端产物、演示密钥隔离文件与 nginx 配置语法全部就绪。")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    rc = cmd_check(args)
    if rc != 0:
        print("已拒绝启动：必须先把门锁与配置准备好（先装锁、再开门）。", file=sys.stderr)
        return rc
    env = _compose_env(args)
    cmd = _docker_compose_base(args.https) + ["up", "-d"]
    if args.build:
        cmd.append("--build")
    _run(cmd, env=env)

    http_port = int(env["PUB_DEMO_PORT"]) if not args.https else int(env["PUB_DEMO_HTTP_PORT"])
    main_port = int(env["PUB_DEMO_HTTPS_PORT"]) if args.https else http_port
    deadline = time.time() + 90
    last_code = -1
    while time.time() < deadline:
        last_code = _probe_local_auth(main_port, https=args.https)
        health = _probe_app_container_health(args.https)
        if last_code in (200, 401) and health == "healthy":
            break
        time.sleep(2)
    health = _probe_app_container_health(args.https)
    if last_code not in (200, 401) or health != "healthy":
        print(f"启动后健康检查未达标（HTTP 探测码={last_code}，app 健康={health}），可用 down 回退并查看日志。", file=sys.stderr)
        return 1

    print("公网演示实例已就绪（仅本机/隧道回环或指定绑定地址可访问，未做公网端口映射）：")
    print(f"  账号：{args.user_hint or '见 init 时指定的用户名'}（密码为 init 设置的口令）")
    print(f"  HTTP 入口：http://{args.bind}:{http_port}/ （当前主入口未带口令探测返回 {last_code}，401 说明 Basic Auth 门锁已生效）")
    if args.https:
        print(f"  HTTPS 入口：https://{args.bind}:{int(env['PUB_DEMO_HTTPS_PORT'])}/ （记得在 DNS 把域名 A 记录指向本机公网 IP）")
    if args.bind == "127.0.0.1":
        print("  当前仅绑回环 127.0.0.1：局域网/公网均无法直接访问；接 Cloudflare Tunnel 时回源填 http://127.0.0.1:" + str(http_port))
    print("  回退命令：python scripts/pub_demo.py down（只停演示实例，正式 compose 与 ./data 完全不动）")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    proc = subprocess.run(_docker_compose_base(args.https) + ["ps"], cwd=str(ROOT), env=_compose_env(args))
    return int(proc.returncode)


def cmd_down(args: argparse.Namespace) -> int:
    cmd = _docker_compose_base(args.https) + ["down", "--remove-orphans"]
    if args.clean:
        # compose 的 -v 只删本 compose 声明的命名卷（pubdemo_data/pubdemo_output），绝不删 bind mount 的宿主目录
        cmd.append("-v")
    proc = subprocess.run(cmd, cwd=str(ROOT), env=_compose_env(args))
    if proc.returncode != 0:
        return int(proc.returncode)
    leftover = _run(
        ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT_NAME}", "--format", "{{.Names}}"],
        check=True,
    ).stdout.strip()
    if leftover:
        print(f"仍有残留容器未清理：{leftover}", file=sys.stderr)
        return 1
    print(f"演示实例 {PROJECT_NAME} 已全部停止并清理容器/网络" + ("（含专属数据卷）。" if args.clean else "（演示数据卷已保留，可再次 up）。"))
    print("回退完成：正式 compose 项目与仓库 ./data、./output 未做任何改动。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI-Bid-Agent 公网演示实例管理（隔离沙箱 + Basic Auth + 接口白名单）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="生成演示口令文件 htpasswd 与空演示 secrets")
    p_init.add_argument("--user", default="judge", help="演示用户名（默认 judge）")
    p_init.add_argument("--password", default="", help="演示口令（不传则读环境变量 PUB_DEMO_PASSWORD 或交互输入）")
    p_init.add_argument("--force", action="store_true", help="覆盖已存在的 htpasswd")
    p_init.set_defaults(func=cmd_init)

    for name in ("check", "status"):
        p = sub.add_parser(name)
        p.add_argument("--https", action="store_true", help="使用自有域名 HTTPS 直连叠加层")
        p.add_argument("--cert-dir", default="", help="证书目录（内含 fullchain.pem 与 privkey.pem）")
        p.add_argument("--bind", default="127.0.0.1")
        p.add_argument("--port", type=int, default=0)
        p.add_argument("--http-port", type=int, default=0)
        p.set_defaults(func=cmd_check if name == "check" else cmd_status)

    p_up = sub.add_parser("up", help="检查通过后启动独立演示实例")
    p_up.add_argument("--https", action="store_true", help="使用自有域名 HTTPS 直连叠加层")
    p_up.add_argument("--cert-dir", default="", help="证书目录（内含 fullchain.pem 与 privkey.pem）")
    p_up.add_argument("--bind", default="127.0.0.1", help="绑定地址：默认仅 127.0.0.1 回环；公网直连显式传 0.0.0.0")
    p_up.add_argument("--port", type=int, default=0, help="对外主端口（HTTP 默认 18080，HTTPS 默认 18443）")
    p_up.add_argument("--http-port", type=int, default=0, help="HTTPS 模式下跳转用的宿主 HTTP 端口（默认 18081）")
    p_up.add_argument("--build", action="store_true", help="启动前重建演示 app 镜像（tag 为 bidagent-pubdemo-app，不覆盖正式 deploy-app 镜像）")
    p_up.add_argument("--user-hint", default="", help="打印提示用的用户名（不影响认证）")
    p_up.set_defaults(func=cmd_up)

    p_down = sub.add_parser("down", help="停止演示实例并回退（默认保留演示数据卷）")
    p_down.add_argument("--https", action="store_true")
    p_down.add_argument("--cert-dir", default="")
    p_down.add_argument("--clean", action="store_true", help="连同演示专属命名卷一起删除（正式数据不受影响）")
    p_down.add_argument("--bind", default="127.0.0.1")
    p_down.add_argument("--port", type=int, default=0)
    p_down.add_argument("--http-port", type=int, default=0)
    p_down.set_defaults(func=cmd_down)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = args.func(args)
        return int(rc or 0)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
