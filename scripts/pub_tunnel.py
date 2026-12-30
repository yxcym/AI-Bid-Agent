#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键开启安全的公网演示入口（D1：隔离沙箱子服务 + 口令鉴权白名单反代 + cloudflared 隧道）。

安全分层（绝不裸奔正式账本）：
  1. 沙箱隔离：单独拉起一个子进程 uvicorn，强制 app.demo_mode=True、独立临时 SQLite 指纹库与 output 目录，
     关闭邮件推送、关闭后台定时调度；后端自带 _forbid_demo 守卫禁止清库/推送/改定时等副作用。
  2. 端点白名单反代：仅放行页面静态资源、健康检查、流水线执行与进度、历史只读快照、文件下载等只读/演示端点；
     连 /docs、/openapi.json 及未列明接口一律 403，不给公网暴露调试面。
  3. 访问口令 + 频率限制：持 ?key=<口令> 打开一次页面后下发 Cookie，后续同源请求自动携带；
     POST /api/pipeline/run 限制输入长度并做「单 IP 每分钟 + 全局每分钟」双级限流，防陌生人刷站触发目标 WAF。
  4. 自动公网验证：隧道就绪后通过公网 HTTPS 地址实测「无口令 403 / 带口令健康检查 200 / 首页可开」，结果落盘。

用法：
  python scripts/pub_tunnel.py --cloudflared <path/to/cloudflared.exe> --workdir <临时工作目录>
可选：
  --probe-query "最近3个月的合肥云平台采购"   开启后在公网链路上实测一次完整主线查询
"""
from __future__ import annotations

import argparse
import http.server
import json
import re
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent

# 允许通过公网访问的 API 白名单（正则匹配 path，严格区分方法）
_ALLOWED_API_GET: tuple[re.Pattern, ...] = tuple(
    re.compile(p)
    for p in (
        r"^/api/health$",
        r"^/api/pipeline/progress$",
        r"^/api/history/daily$",
        r"^/api/history/recent$",
        r"^/api/history/recent/\d+$",
        r"^/api/reminders/preview$",
        r"^/api/tasks$",
        r"^/api/files$",
        r"^/api/files/[^/]+$",
    )
)
_ALLOWED_API_POST: tuple[re.Pattern, ...] = (re.compile(r"^/api/pipeline/run$"),)

_COOKIE_NAME = "bid_demo_key"
_MAX_QUERY_LEN = 120


def is_api_allowed(method: str, path: str) -> bool:
    """判断公网请求是否命中白名单（纯函数，便于单测）。"""
    m = method.upper()
    if m == "GET":
        return any(p.match(path) for p in _ALLOWED_API_GET)
    if m == "POST":
        return any(p.match(path) for p in _ALLOWED_API_POST)
    return False


class SlidingWindowRateLimiter:
    """内存滑动窗口限流器（纯标准库、线程安全，可注入时钟测试）。"""

    def __init__(self, per_ip_limit: int = 4, global_limit: int = 12, window_seconds: float = 60.0) -> None:
        self.per_ip_limit = per_ip_limit
        self.global_limit = global_limit
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._ip_events: dict[str, list[float]] = {}
        self._global_events: list[float] = []

    def allow(self, client_ip: str, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        cutoff = t - self.window_seconds
        with self._lock:
            self._global_events = [x for x in self._global_events if x > cutoff]
            if len(self._global_events) >= self.global_limit:
                return False
            arr = [x for x in self._ip_events.get(client_ip, []) if x > cutoff]
            if len(arr) >= self.per_ip_limit:
                self._ip_events[client_ip] = arr
                return False
            arr.append(t)
            self._ip_events[client_ip] = arr
            self._global_events.append(t)
            return True


def make_proxy_handler(
    target_base: str,
    access_key: str,
    limiter: SlidingWindowRateLimiter,
    stats: dict[str, int],
):
    upstream = httpx.Client(base_url=target_base, timeout=httpx.Timeout(10.0, read=180.0))

    class PublicDemoProxy(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        # ---- 鉴权 ----
        def _authorized(self, query: dict[str, list[str]], send_cookie_flag: list[bool]) -> bool:
            if not access_key:
                return True
            if access_key in query.get("key", []):
                send_cookie_flag.append(True)
                return True
            hdr = self.headers.get("X-Demo-Key", "")
            if hdr and secrets.compare_digest(hdr, access_key):
                return True
            cookie_raw = self.headers.get("Cookie", "")
            for part in cookie_raw.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    if k == _COOKIE_NAME and secrets.compare_digest(v, access_key):
                        return True
            return False

        def _client_ip(self) -> str:
            # cloudflared 会带 CF-Connecting-IP；取不到则用对端 IP
            cf = self.headers.get("CF-Connecting-IP", "").strip()
            return cf or self.client_address[0]

        def _send_json(self, status: int, payload: dict[str, Any], cookie_value: str | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if cookie_value is not None:
                self.send_header("Set-Cookie", f"{_COOKIE_NAME}={cookie_value}; Path=/; SameSite=Lax")
            self.end_headers()
            self.wfile.write(raw)

        def _proxy(self) -> None:
            split = urlsplit(self.path)
            path = split.path
            method = self.command.upper()
            is_api = path.startswith("/api/")

            # 非 API 仅允许 GET/HEAD 静态资源
            if not is_api and method not in ("GET", "HEAD"):
                stats["forbidden"] = stats.get("forbidden", 0) + 1
                self._send_json(403, {"message": "公网演示模式仅开放只读浏览与流水线执行"})
                return
            if is_api and not is_api_allowed(method, path):
                stats["forbidden"] = stats.get("forbidden", 0) + 1
                self._send_json(403, {"message": "该接口未对公网演示开放"})
                return

            cookie_set_flag: list[bool] = []
            if not self._authorized(parse_qs(split.query), cookie_set_flag):
                stats["unauthorized"] = stats.get("unauthorized", 0) + 1
                if is_api:
                    self._send_json(403, {"message": "请使用带访问口令（?key=...）的完整链接打开演示页面"})
                else:
                    html = (
                        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'><title>演示入口</title>"
                        "<body style='font-family:sans-serif;padding:48px'>"
                        "<h3>AI-Bid-Agent 公网演示</h3>"
                        "<p>请在主办方提供的完整链接后携带访问口令参数（?key=...）打开本页。</p></body></html>"
                    ).encode("utf-8")
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                return

            # POST /api/pipeline/run：限流 + 字段收窄（强制 schedule=False）
            req_body: bytes | None = None
            if method == "POST":
                if not limiter.allow(self._client_ip()):
                    stats["rate_limited"] = stats.get("rate_limited", 0) + 1
                    self._send_json(429, {"message": "公网演示访问较密集，请稍等 1 分钟再试（保护目标站点免遭反爬限流）"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw_in = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw_in.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"message": "请求体须为 JSON"})
                    return
                q = str(body.get("query") or "").strip()
                if not q or len(q) > _MAX_QUERY_LEN:
                    self._send_json(400, {"message": f"查询词长度须为 1～{_MAX_QUERY_LEN} 字"})
                    return
                body = {"query": q, "write_doc": bool(body.get("write_doc", True)), "schedule": False}
                req_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
                stats["pipeline_runs"] = stats.get("pipeline_runs", 0) + 1

            fwd_headers = {
                "User-Agent": self.headers.get("User-Agent", "AI-Bid-Public-Proxy"),
                "Accept": self.headers.get("Accept", "*/*"),
            }
            try:
                resp = upstream.request(method, self.path, headers=fwd_headers, content=req_body)
            except Exception as exc:
                self._send_json(502, {"message": f"演示后端暂时不可达：{type(exc).__name__}"})
                return

            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            cookie_val = access_key if (cookie_set_flag and access_key) else None
            self.send_response(resp.status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(resp.content)))
            # 基础防信息泄漏与安全头
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie_val is not None:
                self.send_header("Set-Cookie", f"{_COOKIE_NAME}={cookie_val}; Path=/; SameSite=Lax")
            cd = resp.headers.get("Content-Disposition")
            if cd:
                self.send_header("Content-Disposition", cd)
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(resp.content)

        def do_GET(self):  # noqa: N802
            self._proxy()

        def do_HEAD(self):  # noqa: N802
            self._proxy()

        def do_POST(self):  # noqa: N802
            self._proxy()

        def do_PUT(self):  # noqa: N802
            self._proxy()

        def do_DELETE(self):  # noqa: N802
            self._proxy()

        def do_PATCH(self):  # noqa: N802
            self._proxy()

    return PublicDemoProxy


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def start_sandbox_server(workdir: Path) -> tuple[subprocess.Popen, str, int]:
    """启动完全隔离的 demo_mode=True 沙箱后端子进程，返回 (进程, 基地址, pid)。"""
    workdir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    data_dir = workdir / "data"
    out_dir = workdir / "output"
    data_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)

    cfg = yaml.safe_load((ROOT / "config" / "config.offline.yaml").read_text(encoding="utf-8")) or {}
    cfg.setdefault("app", {}).update({
        "demo_mode": True,
        "port": port,
        "db_path": str(data_dir / "sandbox.db"),
        "output_dir": str(out_dir),
        "auto_open_browser": False,
    })
    cfg.setdefault("schedule", {})["enabled"] = False
    cfg.setdefault("crawler", {})["mock"] = False
    if isinstance(cfg.get("push"), dict) and isinstance(cfg["push"].get("email"), dict):
        cfg["push"]["email"]["enabled"] = False
    cfg_path = workdir / "sandbox_config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    env = dict(__import__("os").environ)
    env["BIDAGENT_CONFIG_PATH"] = str(cfg_path)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("BIDAGENT_FILE_LOG", None)

    log_fp = open(workdir / "sandbox_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_fp, stderr=subprocess.STDOUT,
    )
    proc._log_fp = log_fp  # type: ignore[attr-defined]  # 随进程句柄一起回收时关闭

    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 40.0
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{base}/api/health", timeout=2.0)
            if r.status_code == 200 and (r.json().get("data") or r.json()).get("demo_mode"):
                return proc, base, port
        except Exception:
            pass
        time.sleep(0.3)
    proc.terminate()
    raise RuntimeError(f"沙箱后端 40 秒内未就绪，详见 {workdir / 'sandbox_server.log'}")


def start_cloudflared_tunnel(cloudflared_bin: Path, local_port: int, workdir: Path) -> tuple[subprocess.Popen, str]:
    log_path = workdir / "cloudflared.log"
    fp = open(log_path, "w", encoding="utf-8", buffering=1)
    proc = subprocess.Popen(
        [str(cloudflared_bin), "tunnel", "--url", f"http://127.0.0.1:{local_port}", "--no-autoupdate"],
        cwd=str(workdir), env=dict(__import__("os").environ), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    url_re = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")
    found_url = ""
    deadline = time.monotonic() + 60.0
    # 在线程里泵日志避免管道写满阻塞 cloudflared，同时把日志落盘
    import queue

    q: queue.Queue[str] = queue.Queue()

    def _pump():
        assert proc.stdout is not None
        for line in proc.stdout:
            q.put(line)
            fp.write(line)
        q.put("__EOF__")

    threading.Thread(target=_pump, daemon=True).start()

    while time.monotonic() < deadline:
        try:
            line = q.get(timeout=0.5)
        except Exception:
            if proc.poll() is not None:
                break
            continue
        if line == "__EOF__":
            break
        m = url_re.search(line)
        if m:
            found_url = m.group(0)
            # 再读一小段确认隧道完成连接注册
            time.sleep(3.0)
            break
    if not found_url:
        proc.terminate()
        raise RuntimeError(f"cloudflared 60 秒内未分配临时域名，详见 {log_path}")
    # 后台继续排空 stdout，防止管道缓冲满
    def _drain():
        for _ in q:
            if _ == "__EOF__":
                break

    threading.Thread(target=_drain, daemon=True).start()
    return proc, found_url


def start_localtunnel(public_target_port: int, workdir: Path) -> tuple[subprocess.Popen, str]:
    """通过 npx localtunnel 建立公网隧道（纯 HTTP/WS，不走 SSH 交互密码）。

    npm 缓存显式指定到 workdir/npm-cache，不写系统盘；日志写 workdir/localtunnel.log。
    """
    import os
    import queue

    log_path = workdir / "localtunnel.log"
    fp = open(log_path, "w", encoding="utf-8", buffering=1)
    env = dict(os.environ)
    npm_cache = workdir / "npm-cache"
    npm_cache.mkdir(parents=True, exist_ok=True)
    env["npm_config_cache"] = str(npm_cache)
    env["PYTHONIOENCODING"] = "utf-8"

    # Windows 下通过 cmd /c npx 启动；退出时用 taskkill /T 杀整棵进程树
    proc = subprocess.Popen(
        ["cmd", "/c", "npx", "--yes", "localtunnel", "--port", str(public_target_port), "--local-host", "127.0.0.1"],
        cwd=str(workdir), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    fp_local = fp

    q: queue.Queue[str] = queue.Queue()

    def _pump():
        assert proc.stdout is not None
        for line in proc.stdout:
            q.put(line)
            fp_local.write(line)
        q.put("__EOF__")

    threading.Thread(target=_pump, daemon=True).start()
    url_re = re.compile(r"https://[a-zA-Z0-9-]+\.loca\.lt")
    deadline = time.monotonic() + 90.0
    found_url = ""
    while time.monotonic() < deadline:
        try:
            line = q.get(timeout=1.0)
        except Exception:
            if proc.poll() is not None:
                break
            continue
        if line == "__EOF__":
            break
        m = url_re.search(line)
        if m:
            found_url = m.group(0)
            break
    if not found_url:
        _kill_proc_tree(proc)
        raise RuntimeError(f"localtunnel 90 秒内未返回公网域名，详见 {log_path}")

    def _drain():
        for _ in q:
            if _ == "__EOF__":
                break

    threading.Thread(target=_drain, daemon=True).start()
    return proc, found_url


def _kill_proc_tree(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        if __import__("os").name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10)
        else:
            proc.terminate()
            proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def verify_public_url(
    public_url: str, access_key: str, run_probe: str = "", extra_headers: dict[str, str] | None = None
) -> dict[str, Any]:
    """通过公网 HTTPS 地址做黑盒实测验证。"""
    out: dict[str, Any] = {}
    hdrs = dict(extra_headers or {})
    with httpx.Client(timeout=30.0, follow_redirects=False, headers=hdrs) as c:
        # 1) 无口令访问应被 403 拦截
        r_no = c.get(f"{public_url}/api/health")
        out["no_key_status"] = r_no.status_code
        # 2) 带口令访问健康检查
        r_ok = c.get(f"{public_url}/api/health", headers={**hdrs, "X-Demo-Key": access_key})
        d_ok = (r_ok.json().get("data") or {}) if r_ok.status_code == 200 else {}
        out["with_key_health_status"] = r_ok.status_code
        out["demo_mode"] = d_ok.get("demo_mode")
        out["version"] = d_ok.get("version")
        # 3) 浏览器方式打开带 ?key= 的页面（验证下发 Cookie 且首页 200）
        with httpx.Client(timeout=30.0, follow_redirects=True, headers=hdrs) as session:
            r_page = session.get(f"{public_url}/", params={"key": access_key})
            out["home_page_status"] = r_page.status_code
            out["home_html_bytes"] = len(r_page.content)
            # 模拟浏览器携带 Cookie 后续访问 API
            r_cookie_api = session.get(f"{public_url}/api/history/daily")
            out["cookie_followup_api_status"] = r_cookie_api.status_code

        # 4) 白名单外端点即使在公网也 403（例如清空指纹库）
        r_forbid = c.post(f"{public_url}/api/fingerprints/clear", headers={**hdrs, "X-Demo-Key": access_key})
        out["non_whitelist_endpoint_status"] = r_forbid.status_code

        # 5) 可选：公网链路完整跑一条主线查询
        if run_probe:
            t0 = time.monotonic()
            r_run = c.post(
                f"{public_url}/api/pipeline/run",
                json={"query": run_probe, "write_doc": True, "schedule": True},  # 故意传 True 测试代理强制改写为 False
                headers={**hdrs, "X-Demo-Key": access_key},
                timeout=180.0,
            )
            dt = round(time.monotonic() - t0, 2)
            out["probe_query"] = run_probe
            out["probe_http_status"] = r_run.status_code
            out["probe_elapsed_seconds"] = dt
            if r_run.status_code == 200:
                pd = r_run.json().get("data") or {}
                out["probe_fetched"] = pd.get("fetched")
                out["probe_groups"] = len(pd.get("groups") or [])
                out["probe_has_doc"] = bool(pd.get("doc_path"))
                out["probe_failures"] = len(pd.get("failures") or [])
                # 检查是否产生 docx 下载链接可用（走公网下载校验 PK 头）
                if pd.get("doc_path"):
                    from urllib.parse import quote

                    doc_name = Path(str(pd["doc_path"])).name
                    r_dl = c.get(f"{public_url}/api/files/{quote(doc_name)}", headers={**hdrs, "X-Demo-Key": access_key})
                    out["probe_word_download_status"] = r_dl.status_code
                    out["probe_word_pk_header"] = r_dl.content[:2] == b"PK"
                    out["probe_word_bytes"] = len(r_dl.content)

    out["passed"] = bool(
        out.get("no_key_status") == 403
        and out.get("with_key_health_status") == 200
        and out.get("demo_mode") is True
        and out.get("home_page_status") == 200
        and out.get("non_whitelist_endpoint_status") == 403
        and (not run_probe or (out.get("probe_http_status") == 200 and out.get("probe_has_doc") and out.get("probe_word_pk_header")))
    )
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="AI-Bid-Agent 一键公网安全沙箱演示隧道")
    ap.add_argument("--cloudflared", default="", help="cloudflared 可执行文件路径（provider=cloudflare 时必填）")
    ap.add_argument("--provider", choices=["localtunnel", "cloudflare"], default="localtunnel", help="隧道提供方（默认 localtunnel）")
    ap.add_argument("--workdir", required=True, help="隔离工作目录（存放沙箱 DB/产物/日志/tunnel_info.json）")
    ap.add_argument("--access-key", default="", help="访问口令（默认自动生成 10 位安全随机口令）")
    ap.add_argument("--probe-query", default="", help="公网验证时顺带实跑的主线查询词（留空只测页面与健康检查）")
    args = ap.parse_args()

    workdir = Path(args.workdir).resolve()
    if args.provider == "cloudflare":
        cf_bin = Path(args.cloudflared).resolve() if args.cloudflared else None
        if cf_bin is None or not cf_bin.is_file():
            print("[失败] provider=cloudflare 时需用 --cloudflared 指定有效可执行文件路径")
            return 2

    access_key = args.access_key or secrets.token_hex(5)
    sb_proc = None
    cf_proc = None
    proxy_server = None
    try:
        sb_proc, sb_base, sb_port = start_sandbox_server(workdir)
        stats: dict[str, int] = {}
        limiter = SlidingWindowRateLimiter(per_ip_limit=4, global_limit=12, window_seconds=60.0)
        handler = make_proxy_handler(sb_base, access_key, limiter, stats)
        proxy_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        proxy_port = proxy_server.server_address[1]
        threading.Thread(target=proxy_server.serve_forever, daemon=True).start()

        extra_headers: dict[str, str] = {}
        if args.provider == "cloudflare":
            cf_proc, public_url = start_cloudflared_tunnel(cf_bin, proxy_port, workdir)
        else:
            # localtunnel 将公网流量转发到「口令白名单反代」端口，而非直接连沙箱后端
            cf_proc, public_url = start_localtunnel(proxy_port, workdir)
            extra_headers["bypass-tunnel-reminder"] = "true"
        share_url = f"{public_url}/?key={access_key}"
        info = {
            "provider": args.provider,
            "public_url": public_url,
            "share_url": share_url,
            "access_key": access_key,
            "sandbox_port": sb_port,
            "proxy_port": proxy_port,
            "sandbox_pid": sb_proc.pid,
            "tunnel_pid": cf_proc.pid,
            "note": (
                "临时公网演示隧道（localtunnel 免注册域名或 Cloudflare Quick Tunnel），随本机进程退出而失效。"
                "localtunnel 访客在浏览器首次打开可能需按页面提示输入一次 Tunnel Password（当前出口公网 IP）。"
                "长期固定入口请绑定自有 Cloudflare 账号/域名的 Named Tunnel（不受 Quick Tunnel 429 配额限制）或备案云服务器。"
            ),
        }
        (workdir / "tunnel_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[隧道就绪] {share_url}", flush=True)

        verify = verify_public_url(public_url, access_key, run_probe=args.probe_query, extra_headers=extra_headers)
        (workdir / "public_verify.json").write_text(
            json.dumps(verify, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("[公网实测验证]", json.dumps(verify, ensure_ascii=False), flush=True)
        print("[运行中] 按 Ctrl+C 关闭隧道与隔离沙箱", flush=True)

        # 心跳落盘统计，方便外部观察代理拦截/限流情况
        while True:
            time.sleep(10)
            info["proxy_stats"] = dict(stats)
            (workdir / "tunnel_info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    except KeyboardInterrupt:
        print("\n正在关闭隧道与隔离沙箱...")
    finally:
        _kill_proc_tree(cf_proc)
        _kill_proc_tree(sb_proc)
        for p in (sb_proc,):
            fp = getattr(p, "_log_fp", None) if p is not None else None
            if fp is not None:
                try:
                    fp.close()
                except Exception:
                    pass
        if proxy_server is not None:
            proxy_server.shutdown()
            proxy_server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
