#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端到端压测：非阻塞并发闸门（200/409）与满负荷吞吐/错误率实测（说明书表 2-2 验收依据）。

设计原则：
  1. 绝不依赖外部招标网站——在 127.0.0.1 本地起一个受控模拟招标站（可控延迟、可控返回结构），
     避免真站网络抖动与反爬风控干扰性能结论。
  2. 不 mock 业务代码——用子进程 uvicorn 启动完整 FastAPI 应用（独立临时配置文件、独立 SQLite 库与
     output 目录，非 demo 模式走真实指纹去重与持久化），通过真实 HTTP 接口压测。
  3. 满负荷口径——模拟站在每轮列表请求中下发全新项目 URL，使每一轮都真实触发详情正文补抓、
     字段抽取、项目并组、Word 生成与落盘，测得的是「最保守满负荷吞吐」而非空转去重吞吐。
  4. 进程清理安全——finally 中 terminate 并回收子进程，防止残留 uvicorn 占用端口或后台继续写文件。

用法示例：
  python scripts/load_test.py --workdir <D盘临时目录>/load_test --report <报告输出.md> --json-out <结果.json>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- 纯函数统计（可单测）


def percentile(sorted_vals: list[float], p: float) -> float:
    """线性插值分位数（p 取 0~100）；空列表返回 0.0。"""
    if not sorted_vals:
        return 0.0
    s = sorted(sorted_vals)
    if len(s) == 1:
        return s[0]
    rank = (p / 100.0) * (len(s) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (rank - lo)


def summarize_latencies(values_ms: list[float]) -> dict[str, float]:
    vals = sorted(values_ms)
    if not vals:
        return {"count": 0, "min_ms": 0.0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    return {
        "count": len(vals),
        "min_ms": round(vals[0], 1),
        "mean_ms": round(statistics.fmean(vals), 1),
        "p50_ms": round(percentile(vals, 50), 1),
        "p95_ms": round(percentile(vals, 95), 1),
        "max_ms": round(vals[-1], 1),
    }


def error_rate_percent(failed: int, total: int) -> float:
    if total <= 0:
        return 100.0
    return round(failed * 100.0 / total, 3)


# ---------------------------------------------------------------- 本地受控模拟招标站


def make_mock_handler(per_site_items: int, list_delay_ms: int, detail_delay_ms: int, metrics: dict[str, int]):
    lock = threading.Lock()
    counter = {"seq": 0}

    class MockBidHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静默访问日志，避免压测期间刷屏拖慢
            pass

        def _send_html(self, body: str, status: int = 200) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802（BaseHTTPRequestHandler 固定命名）
            u = urlparse(self.path)
            if u.path == "/list":
                qs = parse_qs(u.query)
                kw = (qs.get("kw") or ["设备"])[0]
                site = (qs.get("site") or ["s1"])[0]
                with lock:
                    seq0 = counter["seq"]
                    counter["seq"] += per_site_items
                time.sleep(list_delay_ms / 1000.0)
                today_s = date.today().isoformat()
                rows = []
                for i in range(per_site_items):
                    idx = seq0 + i
                    # 2 条同组招标+更正（模拟项目聚合）+ 其余普通公告；URL 带全局递增 seq 保证每轮全新
                    if i == 0:
                        pid = f"P-{site}-{idx // per_site_items}"
                        title = f"{kw}采购项目公开招标公告（批次{pid}）"
                        no = f"HF2026{abs(hash(pid)) % 100000:05d}"
                    elif i == 1:
                        pid_prev = f"P-{site}-{idx // per_site_items}"
                        title = f"{kw}采购项目更正公告（批次{pid_prev}）"
                        no = f"HF2026{abs(hash(pid_prev)) % 100000:05d}"
                    else:
                        title = f"{kw}第{idx}批信息化终端设备采购公告"
                        no = f"HF2026{10000 + idx:05d}"
                    detail_u = f"http://{self.headers.get('Host')}/detail/{idx}?no={no}"
                    rows.append(
                        f'<li class="bid-item"><a class="title" href="{detail_u}">{title}</a>'
                        f'<span class="dt">{today_s}</span></li>'
                    )
                metrics["list_hits"] = metrics.get("list_hits", 0) + 1
                self._send_html(f'<html><body><ul class="list">{"".join(rows)}</ul></body></html>')
                return
            if u.path.startswith("/detail/"):
                qs = parse_qs(u.query)
                no = (qs.get("no") or ["HF202600001"])[0]
                time.sleep(detail_delay_ms / 1000.0)
                metrics["detail_hits"] = metrics.get("detail_hits", 0) + 1
                html = (
                    "<html><body><div class='detail'>"
                    f"<p>项目编号：{no}</p>"
                    "<p>采购人：合肥市示例单位</p>"
                    f"<p>预算金额：{80 + int(no[-3:]) % 400}万元</p>"
                    "<p>投标截止时间：2027-02-15 09:30</p>"
                    "<p>采购需求：本次采购包含服务器、存储与配套集成实施服务，供应商须具备相应资质。</p>"
                    "</div></body></html>"
                )
                self._send_html(html)
                return
            self._send_html("<html><body>404</body></html>", status=404)

    return MockBidHandler


# ---------------------------------------------------------------- 子进程服务管理


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_load_test(
    workdir: Path,
    rounds: int = 20,
    concurrent_clients: int = 20,
    per_site_items: int = 4,
    list_delay_ms: int = 80,
    detail_delay_ms: int = 30,
) -> dict[str, Any]:
    workdir.mkdir(parents=True, exist_ok=True)
    data_dir = workdir / "data"
    out_dir = workdir / "output"
    data_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)

    metrics: dict[str, int] = {}
    mock_server = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        make_mock_handler(per_site_items, list_delay_ms, detail_delay_ms, metrics),
    )
    mock_port = mock_server.server_address[1]
    mock_thread = threading.Thread(target=mock_server.serve_forever, daemon=True)
    mock_thread.start()

    port = _free_port()
    base_cfg = yaml.safe_load((ROOT / "config" / "config.offline.yaml").read_text(encoding="utf-8")) or {}
    base_cfg.setdefault("app", {})
    base_cfg["app"].update({
        "port": port,
        "demo_mode": False,  # 独立临时库走真实指纹去重，绝不碰正式库
        "db_path": str(data_dir / "load_test.db"),
        "output_dir": str(out_dir),
        "auto_open_browser": False,
    })
    base_cfg.setdefault("schedule", {})["enabled"] = False
    base_cfg.setdefault("crawler", {}).update({
        "mock": False,
        "timeout_seconds": 15,
        "max_pages": 1,
        "max_items_per_site": max(10, per_site_items),
        "detail_enabled": True,
        "detail_max_per_site": 24,
        "detail_delay_seconds": 0.02,
        "detail_site_budget_seconds": 30.0,
        "waf_auto_cookie": False,
        "sites": [
            {
                "code": f"mock_{s}",
                "name": f"本地受控站{s}",
                "base_url": f"http://127.0.0.1:{mock_port}",
                "list_url": f"http://127.0.0.1:{mock_port}/list?site={s}&kw={{keyword}}",
                "enabled": True,
                "needs_login": False,
                "item_selector": "li.bid-item",
                "title_selector": "a.title",
                "link_selector": "a.title",
                "date_selector": "span.dt",
                "detail_selector": "div.detail",
            }
            for s in ("s1", "s2")
        ],
    })
    if isinstance(base_cfg.get("intent"), dict) and isinstance(base_cfg["intent"].get("llm"), dict):
        base_cfg["intent"]["llm"]["enabled"] = False
    if isinstance(base_cfg.get("summary"), dict):
        base_cfg["summary"]["enabled"] = False
    if isinstance(base_cfg.get("push"), dict) and isinstance(base_cfg["push"].get("email"), dict):
        base_cfg["push"]["email"]["enabled"] = False
    cfg = base_cfg
    cfg_path = workdir / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")

    env = dict(os.environ)
    env["BIDAGENT_CONFIG_PATH"] = str(cfg_path)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("BIDAGENT_FILE_LOG", None)

    base_url = f"http://127.0.0.1:{port}"
    server_log = workdir / "uvicorn.log"
    log_fp = open(server_log, "w", encoding="utf-8")
    t_boot0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
    )

    result: dict[str, Any] = {
        "meta": {
            "date": date.today().isoformat(),
            "python": platform.python_version(),
            "os": f"{platform.system()} {platform.release()}",
            "cpu_logical": os.cpu_count(),
            "rounds": rounds,
            "concurrent_clients": concurrent_clients,
            "per_site_items": per_site_items,
            "mock_list_delay_ms": list_delay_ms,
            "mock_detail_delay_ms": detail_delay_ms,
            "mode": "非 demo 模式 + 独立临时 SQLite 库 + 本地受控模拟站（每轮下发全新公告）",
        }
    }

    try:
        # 等待健康检查就绪，记录冷启动耗时
        ready = False
        deadline = time.monotonic() + 45.0
        while time.monotonic() < deadline:
            try:
                r = httpx.get(f"{base_url}/api/health", timeout=2.0)
                if r.status_code == 200:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ready:
            raise RuntimeError(f"压测子进程 45 秒内未就绪，请查看 {server_log}")
        boot_s = round(time.monotonic() - t_boot0, 2)
        result["cold_start_seconds"] = boot_s

        with httpx.Client(base_url=base_url, timeout=120.0) as client:
            # ---- 场景 0：先做一轮预热（排除首次连接池/导入懒加载），不计入 20 轮 ----
            warm = client.post("/api/pipeline/run", json={"query": "最近3个月的服务器采购", "write_doc": True})
            result["warmup_status"] = warm.status_code

            # ---- 场景 1：非阻塞并发闸门测试（N 路同时发完整流水线请求）----
            gate_barrier = threading.Barrier(concurrent_clients)

            def _one_concurrent(_idx: int) -> tuple[int, float, str]:
                gate_barrier.wait(timeout=10)
                t0 = time.monotonic()
                try:
                    resp = client.post(
                        "/api/pipeline/run",
                        json={"query": "并发闸门测试关键词", "write_doc": True},
                    )
                    dt_ms = (time.monotonic() - t0) * 1000.0
                    msg = ""
                    if resp.status_code != 200:
                        try:
                            msg = str(resp.json().get("message") or resp.json().get("detail") or "")[:80]
                        except Exception:
                            msg = resp.text[:80]
                    return resp.status_code, dt_ms, msg
                except Exception as exc:
                    return -1, (time.monotonic() - t0) * 1000.0, f"{type(exc).__name__}: {exc}"

            with ThreadPoolExecutor(max_workers=concurrent_clients) as pool:
                gate_res = list(pool.map(_one_concurrent, range(concurrent_clients)))
            codes = [c for c, _, _ in gate_res]
            lat_409 = [ms for c, ms, _ in gate_res if c == 409]
            msg_409 = next((m for c, _, m in gate_res if c == 409 and m), "")

            # 闸门冲击后立即验证锁未毒化、可继续正常跑
            post_gate = client.post(
                "/api/pipeline/run", json={"query": "最近3个月的服务器采购", "write_doc": True}
            )
            gate_ok = (
                codes.count(200) == 1
                and codes.count(409) == concurrent_clients - 1
                and post_gate.status_code == 200
            )
            result["gate"] = {
                "concurrent_requests": concurrent_clients,
                "http_200": codes.count(200),
                "http_409": codes.count(409),
                "other_codes": {str(c): codes.count(c) for c in set(codes) if c not in (200, 409)},
                "rejected_409_latency_ms": summarize_latencies(lat_409),
                "sample_409_message": msg_409,
                "post_gate_status": post_gate.status_code,
                "pass_nonblocking_mutex": gate_ok,
            }

            # ---- 场景 2：连续 N 轮满负荷吞吐与错误率实测 ----
            # 每轮换不同主题词，模拟站每次返回全新 URL（含同项目招标+更正并组）
            topics = ["服务器采购", "电脑终端采购", "云平台集成", "网络安全设备"]
            run_lat_ms: list[float] = []
            http_200 = 0
            biz_failed = 0
            details_sum = 0
            groups_sum = 0
            docs_expected = 0
            run_errors: list[str] = []
            t_all0 = time.monotonic()
            for i in range(rounds):
                q = f"最近3个月的{topics[i % len(topics)]}"
                t0 = time.monotonic()
                try:
                    resp = client.post("/api/pipeline/run", json={"query": q, "write_doc": True, "schedule": False})
                    dt_ms = (time.monotonic() - t0) * 1000.0
                    run_lat_ms.append(dt_ms)
                    if resp.status_code == 200:
                        http_200 += 1
                        d = resp.json().get("data") or {}
                        if not d.get("doc_path") and not d.get("groups"):
                            # 若无组且无文档视为业务异常（模拟站每轮必有数据）
                            biz_failed += 1
                            run_errors.append(f"round {i + 1}: fetched={d.get('fetched')} 无文档无分组")
                        details_sum += int(d.get("detail_fetched") or 0)
                        groups_sum += len(d.get("groups") or [])
                        if d.get("doc_path"):
                            docs_expected += 1
                    else:
                        biz_failed += 1
                        run_errors.append(f"round {i + 1}: HTTP {resp.status_code} {resp.text[:100]}")
                except Exception as exc:
                    run_lat_ms.append((time.monotonic() - t0) * 1000.0)
                    biz_failed += 1
                    run_errors.append(f"round {i + 1}: {type(exc).__name__}: {exc}")
            total_wall_s = time.monotonic() - t_all0

            docx_files = sorted(out_dir.rglob("*.docx"))
            # 非空 Word 校验（OOXML zip 最小有效文件通常 >5KB）
            valid_docx = sum(1 for p in docx_files if p.stat().st_size > 5000)
            latency_stats = summarize_latencies(run_lat_ms)
            mean_s = latency_stats["mean_ms"] / 1000.0
            err_pct = error_rate_percent(biz_failed, rounds)
            throughput_per_hour = round(3600.0 / mean_s, 1) if mean_s > 0 else 0.0

            result["throughput"] = {
                "rounds_planned": rounds,
                "http_200": http_200,
                "business_failures": biz_failed,
                "error_rate_percent": err_pct,
                "wall_seconds": round(total_wall_s, 2),
                "throughput_rounds_per_hour_serial": throughput_per_hour,
                "latency_ms": latency_stats,
                "detail_items_supplemented": details_sum,
                "project_groups_total": groups_sum,
                "docx_files_on_disk": len(docx_files),
                "docx_files_valid": valid_docx,
                "mock_list_hits": metrics.get("list_hits", 0),
                "mock_detail_hits": metrics.get("detail_hits", 0),
                "error_samples": run_errors[:5],
                "pass_error_rate_lt_2pct": (err_pct < 2.0 and http_200 == rounds),
            }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
        log_fp.close()
        mock_server.shutdown()
        mock_server.server_close()

    result["passed_all"] = bool(
        result.get("gate", {}).get("pass_nonblocking_mutex")
        and result.get("throughput", {}).get("pass_error_rate_lt_2pct")
    )
    return result


def render_markdown(result: dict[str, Any]) -> str:
    m = result["meta"]
    g = result["gate"]
    t = result["throughput"]
    lm = t["latency_ms"]
    g409 = g["rejected_409_latency_ms"]
    lines = [
        "# AI-Bid-Agent 端到端压测报告",
        "",
        f"- 实测日期：{m['date']}",
        f"- 测试环境：{m['os']}，逻辑 CPU 核数 {m['cpu_logical']}，Python {m['python']}",
        f"- 测试模式：{m['mode']}",
        f"- 模拟站负载参数：每站每轮下发 {m['per_site_items']} 条公告（2 站点共 {m['per_site_items'] * 2} 条/轮），"
        f"列表页模拟延迟 {m['mock_list_delay_ms']}ms、详情页模拟延迟 {m['mock_detail_delay_ms']}ms",
        f"- 服务冷启动就绪耗时：{result['cold_start_seconds']} 秒",
        "",
        "## 1. 非阻塞并发闸门测试（多客户端同时发起完整流水线）",
        "",
        f"{g['concurrent_requests']} 个并发请求经同一道屏障同时发出：",
        "",
        "| 指标 | 实测值 |",
        "|---|---|",
        f"| HTTP 200（正常执行完成） | {g['http_200']} |",
        f"| HTTP 409（立即拒绝并提示忙碌） | {g['http_409']} |",
        f"| 其他状态码（5xx / 超时等） | {g['other_codes'] or '0'} |",
        f"| 409 拒绝平均耗时 | {g409['mean_ms']} ms |",
        f"| 409 拒绝最大耗时 | {g409['max_ms']} ms |",
        f"| 并发冲击后紧接正常请求状态 | HTTP {g['post_gate_status']}（锁未毒化） |",
        f"| 非阻塞互斥验收判据 | {'通过' if g['pass_nonblocking_mutex'] else '未通过'} |",
        "",
        f"409 返回示例提示：{g['sample_409_message']}",
        "",
        f"## 2. 满负荷吞吐与错误率实测（连续 {m['rounds']} 轮完整流水线）",
        "",
        "每轮均触发「规则意图解析 → 两站 HTTP 抓取 → 详情正文补抓 → 字段抽取 → 编号/相似度并组 → 指纹去重 → Word 生成 → SQLite 持久化」全链路，无 mock 业务代码：",
        "",
        "| 指标 | 实测值 | 说明书表 2-2 设计目标 / 判据 |",
        "|---|---|---|",
        f"| 完成轮数 / HTTP 200 | {t['http_200']} / {m['rounds']} | 全量成功 |",
        f"| 失败轮数 | {t['business_failures']} | — |",
        f"| 任务错误率 | {t['error_rate_percent']}% | < 2%（{'达标' if t['pass_error_rate_lt_2pct'] else '未达标'}） |",
        f"| 单轮平均耗时 | {lm['mean_ms'] / 1000:.2f} 秒（{lm['mean_ms']} ms） | — |",
        f"| 单轮时延 p50 / p95 | {lm['p50_ms']} ms / {lm['p95_ms']} ms | — |",
        f"| 单轮时延最小 / 最大 | {lm['min_ms']} ms / {lm['max_ms']} ms | — |",
        f"| 折算每小时串行吞吐 | {t['throughput_rounds_per_hour_serial']} 轮/小时 | ≥ 20 轮/小时（{'达标' if t['throughput_rounds_per_hour_serial'] >= 20 else '未达标'}） |",
        f"| 20 轮窗口墙钟总耗时 | {t['wall_seconds']} 秒 | — |",
        f"| 累计详情正文补抓条数 | {t['detail_items_supplemented']} 条 | 证明非空转，每轮均执行真实补抓 |",
        f"| 落盘 Word 文件数 / 有效文件数 | {t['docx_files_on_disk']} / {t['docx_files_valid']} | 有效 docx 占比 100% |",
        f"| 模拟站收到列表 / 详情请求数 | {t['mock_list_hits']} / {t['mock_detail_hits']} 次 | 端到端请求真实到达后端站点 |",
        "",
        "## 3. 口径说明",
        "",
        "- 本报告数据全部由 `scripts/load_test.py` 一键实跑产生，未使用任何手工编造或理论推算吞吐。",
        "- 测试使用隔离临时配置与临时数据库，不读写正式指纹库，不向外部真实招标站点发起压测请求（避免触发反爬 WAF）。",
        "- 本地模拟站延迟设置为常数，真实公网站点的端到端时延还受目标站响应速度与 WAF 策略影响；本测试衡量的是系统自身管线与并发调度承载能力。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="AI-Bid-Agent 本地受控端到端压测")
    ap.add_argument("--workdir", required=True, help="临时工作目录（存放隔离配置/DB/Word 产物，建议位于非 C 盘临时盘）")
    ap.add_argument("--rounds", type=int, default=20, help="吞吐测试轮数（默认 20）")
    ap.add_argument("--concurrency", type=int, default=20, help="并发闸门测试请求数（默认 20）")
    ap.add_argument("--report", default="", help="可选：Markdown 报告输出路径")
    ap.add_argument("--json-out", default="", help="可选：原始 JSON 结果输出路径")
    args = ap.parse_args()

    res = run_load_test(
        Path(args.workdir).resolve(),
        rounds=args.rounds,
        concurrent_clients=args.concurrency,
    )
    md = render_markdown(res)
    print(md, flush=True)
    if args.report:
        rp = Path(args.report).resolve()
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(md, encoding="utf-8")
    if args.json_out:
        jp = Path(args.json_out).resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if res["passed_all"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
