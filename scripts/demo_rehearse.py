"""演示前预检与当日最佳演示词推荐（竞赛 5 分钟演示脚本配套工具）。

只读预检部分（health / 首页可达 / 启用站点）不写任何数据；
试跑部分默认只在 demo_mode=True（演示沙箱账本，不碰正式指纹库、不推送）下执行，
非演示模式必须显式传 --i-know-nondemo 才允许试跑。

用法：
    # 快速预检（推荐演示前 5 分钟跑：跑 4 条预置词 + 1 次 400 输入校验，约 30~60 秒）
    python scripts/demo_rehearse.py --quick --out rehearsal-report.md

    # 完整候选池扫描（约 2~3 分钟，自动按多阶段并组/延期/预算/未过期截止打分推荐当日主线）
    python scripts/demo_rehearse.py --full --out rehearsal-report.md

    # 只检查服务健康与演示开关，不触发抓取（2 秒内完成）
    python scripts/demo_rehearse.py --skip-runs
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

# 预置演示词（与 docs/演示脚本.md 对齐；真实站点每天更新，口播数字以脚本实测为准）
PRESET_P1 = "最近3个月的合肥云平台采购"
PRESET_P2 = "最近3个月的合肥电脑采购"
PRESET_P3 = "最近1个月的合肥服务器，只要招标公告不要中标"
ZERO_HIT_CANDIDATE = "最近1个月的合肥学校实验室设备"

QUICK_QUERIES: list[tuple[str, str]] = [
    ("P1 主线（7天内可投大标/编号并组）", PRESET_P1),
    ("P2 扩展（延期变更与多阶段筛选）", PRESET_P2),
    ("P3 阶段偏好与排除词", PRESET_P3),
    ("P4 零命中候选（不产空 Word）", ZERO_HIT_CANDIDATE),
]

EXTRA_FULL_QUERIES: list[tuple[str, str]] = [
    ("F1 候选·3月人工智能", "最近3个月的合肥人工智能采购"),
    ("F2 候选·3月电子政务", "最近3个月的合肥电子政务采购"),
    ("F3 候选·2月医疗设备", "最近2个月的合肥医疗设备采购"),
    ("F4 候选·1月物业", "最近1个月的合肥物业采购"),
    ("F5 候选·3月空调", "最近3个月的合肥空调采购"),
    ("F6 候选·3月系统集成", "最近3个月的合肥系统集成采购"),
]

# 触发 400 意图校验（不抓站、不产文档、不写指纹）的固定句式
BAD_QUERY_FOR_400 = "最近3个月的合肥设备采购"


def parse_date_prefix(text: str | None) -> date | None:
    """从 '2026-12-30' 或 '2026-12-30 09:30' 中取日期；空串或非法格式返回 None。"""
    if not text:
        return None
    s = str(text).strip()[:10]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


_NON_ACTIVE_KINDS = ("结果公示", "终止废标", "合同公示", "意向公开")


def _stage_kind_of(s: dict[str, Any]) -> str:
    return str(s.get("stage_kind") or s.get("stage") or "").strip()


def _deadline_passed(raw: str, today: date | datetime) -> bool:
    """传入 date 按日期比（兼容纯日期口径）；传入 datetime 按时刻精确比（09:30 已过时当天也算过期）。"""
    d = parse_date_prefix(raw)
    if d is None:
        return False
    if isinstance(today, datetime) and len(raw.strip()) >= 16 and ":" in raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(raw.strip()[:19], fmt) < today
            except ValueError:
                continue
    t_date = today.date() if isinstance(today, datetime) else today
    return d < t_date


def summarize_result(data: dict[str, Any], today: date | datetime) -> dict[str, Any]:
    """把一次流水线返回的 data 汇总成演示口播与推荐打分用的指标。

    与前端筛选口径对齐（2026-12-30 修复「已终止项目仍被算有未过期截止」问题）：
    - `due_in_7_groups`：与前端「7 天内截止」chip 一致（组内最新阶段非结果/终止/合同/意向，且组有效截止距今 0~7 天）。
    - `active_future_groups`：最新阶段未出结果/终止、且组内有效截止尚未过期（传 datetime 时精确到时分）的组数。
    """
    t_date = today.date() if isinstance(today, datetime) else today
    groups = data.get("groups") or []
    stages_all = [s for g in groups for s in (g.get("stages") or [])]
    budget_n = 0
    deadline_n = 0
    future_ddl_n = 0
    for s in stages_all:
        fields = s.get("fields") or {}
        if str(fields.get("budget") or "").strip():
            budget_n += 1
        ddl_raw = str(fields.get("deadline") or s.get("deadline") or "").strip()
        if ddl_raw:
            deadline_n += 1
            if parse_date_prefix(ddl_raw) is not None and not _deadline_passed(ddl_raw, today):
                future_ddl_n += 1

    due_in_7_groups = 0
    active_future_groups = 0
    for g in groups:
        st_list = g.get("stages") or []
        if not st_list:
            continue
        latest_kind = _stage_kind_of(st_list[0])
        # 取组内第一个非空截止（stages 按日期倒序，最新在前）
        g_ddl_raw = ""
        for s in st_list:
            cand = str((s.get("fields") or {}).get("deadline") or s.get("deadline") or "").strip()
            if cand:
                g_ddl_raw = cand
                break
        d_obj = parse_date_prefix(g_ddl_raw) if g_ddl_raw else None
        days_left = (d_obj - t_date).days if d_obj is not None else None
        if latest_kind not in _NON_ACTIVE_KINDS and days_left is not None and 0 <= days_left <= 7:
            due_in_7_groups += 1
        if latest_kind not in _NON_ACTIVE_KINDS and g_ddl_raw and not _deadline_passed(g_ddl_raw, today):
            active_future_groups += 1

    doc_path = data.get("doc_path") or ""
    doc_name = doc_path.replace("\\", "/").split("/")[-1] if doc_path else ""
    summary = data.get("summary") or {}
    intent = data.get("intent") or {}
    failures = data.get("failures") or []

    return {
        "fetched": int(data.get("fetched") or 0),
        "fresh": int(data.get("fresh") or 0),
        "filtered": int(data.get("filtered") or 0),
        "detail_fetched": int(data.get("detail_fetched") or 0),
        "groups": len(groups),
        "multi_stage": sum(1 for g in groups if len(g.get("stages") or []) >= 2),
        "by_no": sum(1 for g in groups if str(g.get("project_no") or "").strip()),
        "max_group": max((len(g.get("stages") or []) for g in groups), default=0),
        "extended": sum(1 for g in groups if g.get("extended")),
        "deadline_changed": sum(1 for g in groups if g.get("deadline_changed")),
        "budget_items": budget_n,
        "deadline_items": deadline_n,
        "future_deadline_items": future_ddl_n,
        "active_future_groups": active_future_groups,
        "due_in_7_groups": due_in_7_groups,
        "summary_mode": summary.get("mode"),
        "doc_name": doc_name,
        "has_doc": bool(doc_name),
        "keyword": intent.get("keyword"),
        "parser": intent.get("parser"),
        "exclude_keywords": intent.get("exclude_keywords") or [],
        "stage_filter": intent.get("stage_filter") or [],
        "failures_count": len(failures),
        "notes": data.get("notes") or [],
    }


def score_main_candidate(stats: dict[str, Any]) -> float:
    """主线推荐分：小而精、有未过期截止、能一眼讲清编号并组/延期/截止变更的词优先。

    未过期截止权重高（评委能看到「还剩 X 天」而不是一排「已截止」）；
    组数 <= 5 给聚焦奖励（一页内看完，5 分钟口播不绕）。
    硬门槛：failures_count > 0（有站点未抓到，如触发反爬质询）一律不推荐。
    """
    if stats.get("failures_count", 0) > 0:
        return -1.0
    if stats["fetched"] <= 0 or stats["groups"] <= 0:
        return -1.0
    score = 0.0
    score += 25 if stats["extended"] > 0 else 0
    score += 20 if stats["deadline_changed"] > 0 else 0
    score += min(stats.get("active_future_groups", stats["future_deadline_items"]), 4) * 14
    score += min(stats.get("due_in_7_groups", 0), 2) * 10
    score += min(stats["budget_items"], 5) * 3
    score += min(stats["multi_stage"], 3) * 8
    score += min(stats["by_no"], 3) * 2
    score += min(stats["max_group"], 5) * 3
    if stats["groups"] <= 5:
        score += 20
    elif stats["groups"] <= 15:
        score += 5
    score -= stats["failures_count"] * 15
    return score


def pick_main_pair(
    candidates: list[tuple[str, str, dict[str, Any]]],
) -> tuple[tuple[str, str, dict[str, Any]] | None, tuple[str, str, dict[str, Any]] | None]:
    """返回 (首选主线, 备选主线)。

    默认保留固定脚本主线 PRESET_P1（讲稿稳定）；当 P1 已无未过期截止且亮点分明显
    低于池内最佳词时，才把最佳词推为首选、P1 降为备选，避免跨月演示失效。
    """
    scored = sorted(
        ((score_main_candidate(st), label, q, st) for label, q, st in candidates),
        key=lambda x: x[0],
        reverse=True,
    )
    best = next(((label, q, st) for sc, label, q, st in scored if sc > 0), None)
    preset = next(((label, q, st) for label, q, st in candidates if q == PRESET_P1), None)
    if preset is not None and preset[2]["has_doc"] and preset[2]["groups"] >= 1 and preset[2].get("failures_count", 0) == 0:
        preset_score = score_main_candidate(preset[2])
        best_score = score_main_candidate(best[2]) if best is not None else -1.0
        preset_inactive = preset[2].get("active_future_groups", preset[2]["future_deadline_items"]) == 0
        if (
            best is not None
            and best[1] != PRESET_P1
            and preset_inactive
            and preset_score < best_score - 25
        ):
            return best, preset
        backup = best if best is not None and best[1] != PRESET_P1 else None
        if backup is None:
            backup = next(((l, q, st) for _, l, q, st in scored if q != PRESET_P1 and score_main_candidate(st) > 0), None)
        return preset, backup
    return best, None


def score_showcase_candidate(stats: dict[str, Any]) -> float:
    """扩展推荐分：组多、多阶段全生命周期、字段多，适合演示读侧筛选与排序。"""
    if stats.get("failures_count", 0) > 0:
        return -1.0
    if stats["fetched"] < 8 or stats["multi_stage"] < 2:
        return -1.0
    score = (
        stats["groups"] * 1
        + stats["multi_stage"] * 6
        + min(stats["max_group"], 6) * 4
        + min(stats["budget_items"], 10) * 2
        + min(stats["future_deadline_items"], 10) * 3
        + stats["extended"] * 8
    )
    score -= stats["failures_count"] * 15
    return score


def can_run_probes(health_data: dict[str, Any], allow_nondemo: bool) -> tuple[bool, str]:
    """安全闸：默认只允许在演示沙箱模式下试跑，防误写正式指纹库。"""
    if health_data.get("demo_mode") is True:
        return True, "演示沙箱模式（每轮独立临时账本，不写正式指纹库、不推送）"
    if allow_nondemo:
        return True, "非演示模式但用户已传 --i-know-nondemo（会写当前数据目录的正式指纹库）"
    return False, "当前 demo_mode=False，试跑会写正式指纹库；请改用离线演示包，或显式加 --i-know-nondemo"


def check_word_download(client: httpx.Client, doc_name: str) -> tuple[bool, int]:
    """下载 Word 并校验 zip/docx 的 PK 文件头，返回 (是否有效, 字节数)。"""
    if not doc_name:
        return False, 0
    with client.stream("GET", f"/api/files/{quote(doc_name, safe='')}") as resp:
        if resp.status_code != 200:
            return False, 0
        raw = bytearray()
        for chunk in resp.iter_bytes():
            raw.extend(chunk)
            if len(raw) > 1024 * 1024:
                break
    return (len(raw) >= 4 and bytes(raw[:2]) == b"PK"), len(raw)


def _fmt_table_row(label: str, query: str, st: dict[str, Any] | None, elapsed: float, word_ok: bool | None) -> str:
    if st is None:
        return f"| {label} | `{query}` | 运行失败 | — | — | — | — | — | — | — |"
    word_cell = "—"
    if st["has_doc"]:
        word_cell = ("可下载" if word_ok else "下载异常") if word_ok is not None else "未测"
    return (
        f"| {label} | `{query}` | {st['fetched']}/{st['fresh']}（筛除 {st['filtered']}）"
        f" | {st['groups']} 组（多阶段 {st['multi_stage']}、最大 {st['max_group']} 阶段；7天内截止筛 {st.get('due_in_7_groups', 0)} 组）"
        f" | 延期 {st['extended']} / 截止变更 {st['deadline_changed']}"
        f" | 预算 {st['budget_items']} / 截止 {st['deadline_items']}（未过期 {st['future_deadline_items']}）"
        f" | {st['summary_mode'] or '—'} | {word_cell} | {elapsed:.1f}s |"
    )


def build_markdown_report(
    *,
    base_url: str,
    generated_at: datetime,
    health: dict[str, Any],
    mode_note: str,
    rows: list[tuple[str, str, dict[str, Any] | None, float, bool | None]],
    error_test: tuple[int, str] | None,
    recommendations: dict[str, str],
) -> str:
    lines = [
        "# 演示前预检与当日演示词推荐报告",
        "",
        f"- 生成时间：{generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 服务地址：{base_url}",
        f"- 后端版本 / 演示模式：{health.get('version')} / `demo_mode={health.get('demo_mode')}`",
        f"- 意图解析器：{health.get('parser')}",
        f"- 安全口径：{mode_note}",
        "",
        "## 一、推荐结论（按本次真站实测打分）",
        "",
    ]
    for k, v in recommendations.items():
        lines.append(f"- **{k}**：{v}")
    lines += [
        "",
        "## 二、预置词与候选词实测明细",
        "",
        "| 用途 | 查询原话 | 抓取/新增 | 并组情况 | 延期/截止变更 | 字段命中 | 摘要模式 | Word | 耗时 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for label, q, st, elapsed, word_ok in rows:
        lines.append(_fmt_table_row(label, q, st, elapsed, word_ok))

    lines += [
        "",
        "## 三、「输入校验拒绝」实测",
        "",
    ]
    if error_test is None:
        lines.append("- 本次未执行（`--skip-runs`）。")
    else:
        code, msg = error_test
        verdict = "符合预期（输入卡下方红条提示改法，进程不崩、可立即重输）" if code == 400 else "状态码与预期 400 不一致，演示前请再核对"
        lines.append(f"- 输入 `{BAD_QUERY_FOR_400}` → HTTP {code}（{verdict}）")
        lines.append(f"- 页面提示原文：{msg}")

    lines += [
        "",
        "## 四、使用提醒",
        "",
        "- 真站公告每天在变：若今天数字与 `docs/演示脚本.md` 中的样例快照不同，以本报告数字为准改口播，不要背死数字。",
        "- 「未过期截止」指截止日 ≥ 报告生成当天；过期项目的截止 chip 会显示「已截止」，属正常时效计算。",
        "- 离线包演示沙箱每轮独立临时账本，所以演示模式下「新增」通常等于过滤后条数；正式增量去重请在非演示加餐段讲。",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI-Bid-Agent 演示前预检与演示词推荐")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="服务根地址（默认 http://127.0.0.1:8000）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quick", action="store_true", help="快速模式：只跑 4 条预置词（默认）")
    mode.add_argument("--full", action="store_true", help="完整模式：额外跑 6 个候选词，推荐当日最佳主线与扩展词")
    parser.add_argument("--skip-runs", action="store_true", help="只查健康与演示开关，不触发抓取")
    parser.add_argument("--i-know-nondemo", action="store_true", help="确认在非演示模式下试跑（会写当前库指纹）")
    parser.add_argument("--timeout", type=float, default=180.0, help="单次流水线超时秒数（默认 180）")
    parser.add_argument("--interval", type=float, default=4.0, help="相邻试跑之间的礼貌间隔秒数，防触发目标站反爬（默认 4，传 0 关闭）")
    parser.add_argument("--out", default="", help="可选：把 Markdown 报告写到指定路径")
    args = parser.parse_args(argv)

    base_url = args.base_url.rstrip("/")
    timeout = httpx.Timeout(10.0, read=args.timeout)
    with httpx.Client(base_url=base_url, timeout=timeout) as client:
        try:
            hresp = client.get("/api/health")
            hresp.raise_for_status()
            hjson = hresp.json()
            health = hjson.get("data") or hjson
        except Exception as exc:
            print(f"[失败] 连不上 {base_url}：{type(exc).__name__}: {exc}")
            print("请先双击离线包里的 AI-Bid-Agent.exe，等 5~10 秒后再跑本预检。")
            return 2

        front_ok = client.get("/").status_code == 200
        print(f"[健康] version={health.get('version')} demo_mode={health.get('demo_mode')} parser={health.get('parser')} 首页200={front_ok}")
        print(f"[目录] data_dir={health.get('data_dir')}")

        ok_gate, mode_note = can_run_probes(health, args.i_know_nondemo)
        print(f"[安全闸] {mode_note}")

        rows: list[tuple[str, str, dict[str, Any] | None, float, bool | None]] = []
        error_test: tuple[int, str] | None = None
        today = date.today()

        if not args.skip_runs:
            if not ok_gate:
                print("[中止] 未在演示模式下运行试跑；仅预检已完成。若只想要健康检查请用 --skip-runs。")
                return 3

            pool = list(QUICK_QUERIES)
            if args.full:
                pool += EXTRA_FULL_QUERIES

            for label, q in pool:
                t0 = datetime.now()
                try:
                    r = client.post("/api/pipeline/run", json={"query": q})
                    elapsed = (datetime.now() - t0).total_seconds()
                    body = r.json()
                    if r.status_code != 200:
                        print(f"[异常] {label} HTTP {r.status_code}: {body.get('message')}")
                        rows.append((label, q, None, elapsed, None))
                        continue
                    data = body.get("data") or body
                    st = summarize_result(data, datetime.now())
                    word_ok: bool | None = None
                    if st["has_doc"]:
                        try:
                            word_ok, size = check_word_download(client, st["doc_name"])
                            if not word_ok:
                                print(f"[警告] {label} Word 下载校验未通过")
                        except Exception as exc:
                            word_ok = False
                            print(f"[警告] {label} Word 下载出错：{exc}")
                    rows.append((label, q, st, elapsed, word_ok))
                    print(
                        f"[完成] {label}: 抓{st['fetched']} 新{st['fresh']} 筛{st['filtered']} | "
                        f"{st['groups']}组(多阶段{st['multi_stage']},最大{st['max_group']}) "
                        f"延期{st['extended']} 变更{st['deadline_changed']} | "
                        f"预算{st['budget_items']} 截止{st['deadline_items']}(未过期{st['future_deadline_items']}) "
                        f"| {elapsed:.1f}s | Word={'OK' if word_ok else ('无' if not st['has_doc'] else '异常')}",
                        flush=True,
                    )
                except Exception as exc:
                    elapsed = (datetime.now() - t0).total_seconds()
                    print(f"[异常] {label} 请求出错：{type(exc).__name__}: {exc}")
                    rows.append((label, q, None, elapsed, None))
                finally:
                    if args.interval > 0:
                        time.sleep(args.interval)

            # 400 输入拒绝测试（在演示沙箱下执行，不抓站不产文档）
            r400 = client.post("/api/pipeline/run", json={"query": BAD_QUERY_FOR_400})
            b400 = r400.json()
            error_test = (r400.status_code, str(b400.get("message") or b400.get("detail") or ""))
            print(f"[输入拒绝测试] HTTP {error_test[0]}：{error_test[1][:60]}…")

        recommendations: dict[str, str] = {}
        cands = [(label, q, st) for label, q, st, _, _ in rows if st is not None]
        main_pick, main_backup = pick_main_pair(cands)
        main_pick_label = "固定主线 P1（复核通过）" if main_pick and main_pick[1] == PRESET_P1 else "当日主线首选（P1 今日表现弱，建议换词）"
        best_show = next(
            (
                (label, q, st)
                for sc, label, q, st in sorted(
                    ((score_showcase_candidate(st), label, q, st) for label, q, st in cands),
                    key=lambda x: x[0],
                    reverse=True,
                )
                if sc > 0
            ),
            None,
        )
        zero_item = next(
            ((label, q, st) for label, q, st in cands if st["fetched"] == 0 and st.get("failures_count", 0) == 0),
            None,
        )

        if main_pick:
            label, q, st = main_pick
            recommendations[main_pick_label] = (
                f"`{q}`（本次实测 {st['fetched']} 条 → {st['groups']} 组，"
                f"多阶段 {st['multi_stage']}、延期 {st['extended']}、截止变更 {st['deadline_changed']}、"
                f"预算 {st['budget_items']}、未过期截止 {st['future_deadline_items']}）"
            )
        else:
            recommendations["当日主线首选"] = "预置池本次未拿到可用主线结果，请检查网络或站点连通性后重跑 --full。"

        if main_backup:
            _, q, st = main_backup
            recommendations["备选主线（P1 失效时替换）"] = (
                f"`{q}`（本次 {st['fetched']} 条 → {st['groups']} 组，延期 {st['extended']}、未过期截止 {st['future_deadline_items']}）"
            )

        if best_show:
            label, q, st = best_show
            recommendations["扩展演示词（读侧筛选/排序）"] = (
                f"`{q}`（本次 {st['fetched']} 条 → {st['groups']} 组，多阶段 {st['multi_stage']} 组，预算 {st['budget_items']} 条）"
            )
        if zero_item:
            recommendations["0 命中/不产空文档演示词"] = f"`{zero_item[1]}`（本轮抓取 0 条，界面显示「本轮无新增条目」）"
        else:
            recommendations["0 命中/不产空文档演示词"] = (
                "预置零命中候选本次有结果；如需演示空态，可现场输极冷门长词（如「最近1天的合肥量子通信卫星载荷专用测试设备」），或直接用非演示模式连跑两次同词看第二次新增=0。"
            )
        recommendations["「失败/降级」演示"] = (
            f"① 现场输入 `{BAD_QUERY_FOR_400}` 触发 400 红条（已验证 HTTP {error_test[0] if error_test else '—'}）；"
            "② 单站故障降级按 docs/演示脚本.md 第 6 节临时副本改 list_url 演练（已验证好站照出 Word + 红色 failures 块 + partial 标签）"
            if error_test is not None
            else "见 docs/演示脚本.md 第 6 节（本次 --skip-runs 未实测）"
        )

        if not args.skip_runs:
            report = build_markdown_report(
                base_url=base_url,
                generated_at=datetime.now(),
                health=health,
                mode_note=mode_note,
                rows=rows,
                error_test=error_test,
                recommendations=recommendations,
            )
            print("\n" + "=" * 60)
            print("推荐结论：")
            for k, v in recommendations.items():
                print(f"- {k}：{v}")
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(report, encoding="utf-8")
                print(f"\n报告已写入：{out_path.resolve()}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
