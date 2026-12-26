# -*- coding: utf-8 -*-
"""E11 演示前真实站点巡检脚本：手动运行（刻意不进 CI，避免外网波动卡流水线）。

对每个启用站点只做：
  1. 抓第 1 页列表（强制 max_pages=1）；
  2. 最多补抓前 N 条（默认 2 条）详情正文；
  3. 纯内存统计：可达性、列表条数、正文长度中位数、带 meta 样板标记的条目数、
     5 个关键字段（budget/deadline/buyer/method/open_time）命中率。

安全边界：
  - 全程纯内存，不实例化指纹库 / 历史库 / 任务调度器，不读写任何正式 SQLite 库；
  - 不生成 Word、不推送任何消息；
  - 需登录态（needs_login）的启用站记为 skipped（设计上就不直连），不计入正常也不计入故障。

退出码：
  - 所有受检站点全部异常（或没有任何可检的启用站）→ 1；
  - 部分站点异常 → 0，但在末尾显著打印失败站点名（方便人一眼看到，同时允许其余好站继续演示）；
  - 全部正常 → 0。

用法：
    python scripts/check_sites.py                       # 巡检 config.yaml 全部启用站
    python scripts/check_sites.py --site hefei_gc --site ccgp
    python scripts/check_sites.py --detail 2 --json-out out.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import AppConfig, SiteConfig, load_config
from app.crawler.extract import count_meta_markers
from app.crawler.registry import build_crawler
from app.intent.rule_parser import RuleIntentParser
from app.models import ParsedIntent
from app.pipeline.fields import extract_fields

FIELD_KEYS = ("budget", "deadline", "buyer", "method", "open_time")


@dataclass
class SiteCheckResult:
    code: str
    name: str
    engine: str
    status: str = "ok"  # ok / error / skipped
    count: int = 0
    median_len: int = 0
    meta_rows: int = 0
    rates: dict[str, float] = field(default_factory=dict)
    detail_ok: int = 0
    elapsed_s: float = 0.0
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "engine": self.engine,
            "status": self.status,
            "count": self.count,
            "median_len": self.median_len,
            "meta_rows": self.meta_rows,
            "rates": {k: round(v, 4) for k, v in self.rates.items()},
            "detail_ok": self.detail_ok,
            "elapsed_s": round(self.elapsed_s, 2),
            "note": self.note,
        }


def _extract_counts(items: list) -> tuple[int, dict[str, float]]:
    if not items:
        return 0, {}
    meta = 0
    hits = {k: 0 for k in FIELD_KEYS}
    for n in items:
        # 与流水线正文样板提示同口径：去掉「【公告概要】」前半段（若有）再数 meta 标记
        body = (n.content or "").split("【公告概要】", 1)[0]
        if count_meta_markers(body):
            meta += 1
        f = extract_fields(n.title or "", n.content or "")
        for k in FIELD_KEYS:
            if f.get(k):
                hits[k] += 1
    total = len(items)
    return meta, {k: hits[k] / total for k in FIELD_KEYS}


def check_one_site(
    cfg: AppConfig,
    site: SiteConfig,
    *,
    detail_limit: int = 2,
    budget_seconds: float = 30.0,
    crawler: Any | None = None,
) -> SiteCheckResult:
    """巡检单个站点。crawler 可注入假客户端供单测使用（生产默认走 build_crawler）。"""
    res = SiteCheckResult(code=site.code, name=site.name, engine=site.engine or "http")
    if site.needs_login:
        res.status = "skipped"
        res.note = "需登录态站点（needs_login=true），设计上不直连，跳过"
        return res

    t0 = time.monotonic()
    if crawler is None:
        crawler = build_crawler(cfg)
    parser = RuleIntentParser(tz=cfg.schedule.timezone)
    available = [s for s in cfg.crawler.sites if s.enabled and not s.needs_login]
    intent: ParsedIntent = parser.parse("最近1个月招标公告", available)
    intent.sites = [site.code]

    try:
        items = crawler.fetch(site, intent)
    except Exception as exc:  # noqa: BLE001 巡检脚本需把任意网络/WAF/解析异常落成表格行
        partial = list(getattr(exc, "partial", None) or [])
        res.elapsed_s = time.monotonic() - t0
        if partial:
            items = partial
            res.note = f"部分抓取后报错（已统计到手的 {len(partial)} 条）：{str(exc).splitlines()[0][:120]}"
        else:
            res.status = "error"
            res.note = f"{type(exc).__name__}: {str(exc).splitlines()[0][:150]}"
            return res

    if detail_limit > 0 and items:
        try:
            done_urls = crawler.fetch_details(
                site, items, limit=detail_limit, budget_seconds=budget_seconds
            )
            res.detail_ok = len(done_urls)
        except Exception as exc:  # noqa: BLE001 详情失败不抹掉列表可达性，写进备注
            res.note = (res.note + "；" if res.note else "") + f"详情补抓异常：{str(exc).splitlines()[0][:100]}"

    res.count = len(items)
    lengths = [len(n.content or "") for n in items]
    res.median_len = int(statistics.median(lengths)) if lengths else 0
    res.meta_rows, res.rates = _extract_counts(items)
    res.elapsed_s = time.monotonic() - t0
    if res.count == 0:
        res.status = "error"
        res.note = (res.note + "；" if res.note else "") + "列表为 0 条（疑似站点改版选择器失效或空页）"
    else:
        res.status = "ok"
    return res


def run_checks(
    cfg: AppConfig,
    *,
    only_codes: list[str] | None = None,
    detail_limit: int = 2,
    crawler: Any | None = None,
) -> tuple[list[SiteCheckResult], int]:
    """跑全部（或指定）启用站，返回 (结果列表, 退出码)。纯内存，不碰数据库与推送。"""
    enabled = [s for s in cfg.crawler.sites if s.enabled]
    if only_codes:
        wanted = set(only_codes)
        enabled = [s for s in enabled if s.code in wanted]
        missing = sorted(wanted - {s.code for s in enabled})
        if missing:
            print(f"提示：指定 code 未命中启用站（或默认停用）：{', '.join(missing)}")

    # 深拷贝配置并强制只抓第 1 页、开启详情补抓，绝不改调用方原对象
    cfg_run = cfg.model_copy(deep=True)
    cfg_run.crawler.max_pages = 1
    cfg_run.crawler.detail_enabled = True

    if crawler is None:
        crawler = build_crawler(cfg_run)

    results: list[SiteCheckResult] = []
    for site in enabled:
        print(f"[巡检中] {site.code} ({site.name}, engine={site.engine or 'http'}) ...", flush=True)
        r = check_one_site(
            cfg_run, site, detail_limit=detail_limit, crawler=crawler
        )
        results.append(r)

    checked = [r for r in results if r.status != "skipped"]
    bad = [r for r in checked if r.status != "ok"]
    all_bad = (len(checked) == 0) or (len(bad) == len(checked))
    return results, (1 if all_bad else 0)


def print_table(results: list[SiteCheckResult]) -> None:
    header = (
        f"{'code':<12} {'状态':<6} {'条数':>4} {'正文中位':>8} {'meta条':>6} "
        f"{'预算':>6} {'截止':>6} {'采购人':>6} {'方式':>6} {'开标':>6} {'耗时':>7}  站点名"
    )
    print("\n" + header)
    print("-" * len(header))
    label_map = {"ok": "正常", "error": "异常", "skipped": "跳过"}
    for r in results:
        rate_cells = " ".join(f"{r.rates.get(k, 0.0) * 100:5.1f}%" if r.rates else "    —" for k in FIELD_KEYS)
        print(
            f"{r.code:<12} {label_map.get(r.status, r.status):<6} {r.count:>4} {r.median_len:>8} {r.meta_rows:>6} "
            f"{rate_cells} {r.elapsed_s:>6.1f}s  {r.name}"
        )
        if r.note:
            print(f"  ↳ 备注: {r.note}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E11 演示前真实站点巡检（只抓第1页+最多N条详情，纯内存不碰库）")
    parser.add_argument("--site", action="append", default=[], help="只巡检指定站点 code，可重复传")
    parser.add_argument("--detail", type=int, default=2, help="每站最多补抓几条详情（默认 2，设 0 不抓详情）")
    parser.add_argument("--json-out", default="", help="可选：把结构化结果另存为 JSON 到指定路径")
    args = parser.parse_args(argv)

    cfg = load_config()
    results, exit_code = run_checks(
        cfg, only_codes=args.site or None, detail_limit=max(0, args.detail)
    )
    print_table(results)

    bad = [r for r in results if r.status == "error"]
    skipped = [r for r in results if r.status == "skipped"]
    ok = [r for r in results if r.status == "ok"]
    print(
        f"\n汇总：正常 {len(ok)} / 异常 {len(bad)} / 跳过 {len(skipped)}；"
        f"退出码 {exit_code}（{'全部受检站点异常或无启用站' if exit_code else '存在可用站点'}）"
    )
    if bad:
        print("异常站点名：" + "、".join(f"{r.name}({r.code})" for r in bad))
    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps({"exit_code": exit_code, "sites": [r.to_dict() for r in results]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"JSON 已写出：{out}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
