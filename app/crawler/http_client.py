"""HTTP 抓取实现：httpx + BeautifulSoup + JSON 字段映射。

两种站点形态：
  * html —— 服务端直出列表页，用 CSS 选择器抽条目
  * json —— 前端 AJAX 数据接口，按字段路径抽条目（详情链接可直取或按模板构造）

适用范围：公开列表页、无登录态。
不适用范围：需要登录、强反爬 —— 这些留给 Playwright 侧车（后续阶段）。
"""

from __future__ import annotations

import json
import re
import time
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote, urljoin

import httpx
from bs4 import BeautifulSoup

from app.common.tz import DEFAULT_TZ, today_in
from app.config import DEFAULT_WINDOW_DAYS, AppConfig, SiteConfig
from app.crawler.base import CrawlError, LoginRequiredError
from app.crawler.extract import extract_detail
from app.models import ParsedIntent, RawNotice

_PLACEHOLDER_RE = re.compile(r"\{(\w+)(?:\.(compact))?\}")


def _first_line(exc: Exception) -> str:
    """httpx 的异常常带多行详情，warnings 里只留第一行。"""
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else type(exc).__name__)[:200]


class _WafChallengeError(Exception):
    """JSON 接口返回了非 JSON 的 HTML 动态质询页（内部信号，不对外抛）。"""


class HttpCrawlerClient:
    last_detail_budget_exceeded = False

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        # WAF 质询 Cookie 缓存：host -> "name=value; ..."，客户端生命周期内跨站点/跨页复用
        self._waf_cookie_cache: dict[str, str] = {}
        self._waf_bootstrapped_hosts: set[str] = set()

    def _host_of(self, url: str) -> str:
        return (httpx.URL(url).host or "").lower()

    def _cookie_headers(self, base_headers: dict[str, str], target_url: str) -> dict[str, str]:
        host = self._host_of(target_url)
        cookie = self._waf_cookie_cache.get(host)
        if cookie:
            merged = dict(base_headers)
            merged["Cookie"] = cookie
            return merged
        return base_headers

    def _fetch_waf_cookie_via_browser(self, site: SiteConfig) -> str:
        """用无头 Chromium 打开站点首页执行 JS 质询，取回 wzws_cid 等 Cookie 拼成 Cookie 头字符串。

        惰性 import、全程异常吞掉返回空串：exe 形态无 Playwright / 浏览器缺失时不影响原有报错路径。
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return ""
        cfg = self._config.crawler
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                try:
                    ctx = browser.new_context(
                        user_agent=cfg.user_agent,
                        locale="zh-CN",
                        viewport={"width": 1440, "height": 900},
                    )
                    page = ctx.new_page()
                    page.goto(site.base_url, wait_until="domcontentloaded", timeout=min(30, cfg.timeout_seconds) * 1000)
                    page.wait_for_timeout(int(cfg.waf_cookie_wait_seconds * 1000))
                    cookies = ctx.cookies(site.base_url)
                finally:
                    browser.close()
            return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))
        except Exception:  # 质询过不了/浏览器启动失败均回退到中文失败可见
            return ""

    def fetch(self, site: SiteConfig, intent: ParsedIntent) -> list[RawNotice]:
        if site.needs_login:
            raise LoginRequiredError(site)

        cfg = self._config.crawler
        notices: list[RawNotice] = []
        base_headers = {"User-Agent": cfg.user_agent, **site.request_headers}
        host = self._host_of(site.list_url)

        for attempt in range(2):
            headers = self._cookie_headers(base_headers, site.list_url)
            try:
                with httpx.Client(
                    timeout=cfg.timeout_seconds,
                    headers=headers,
                    follow_redirects=True,
                ) as client:
                    for page in range(1, cfg.max_pages + 1):
                        url = site.list_url.format(**self._format_map(site, intent, page, self._config.schedule.timezone))
                        try:
                            resp = client.get(url)
                            resp.raise_for_status()
                        except httpx.HTTPStatusError as exc:
                            # 不能 break 了事：静默返回空列表会让「站点 403」在用户眼里变成「本轮 0 条新增」
                            raise CrawlError(
                                f"站点[{site.name}]返回 HTTP {exc.response.status_code}（第 {page} 页）", partial=notices
                            ) from exc
                        except httpx.HTTPError as exc:
                            raise CrawlError(
                                f"站点[{site.name}]请求失败（第 {page} 页）：{_first_line(exc)}", partial=notices
                            ) from exc

                        # 中文站点编码常见 gb2312，httpx 有时猜错
                        resp.encoding = resp.encoding or "utf-8"
                        if site.data_format == "json":
                            try:
                                items = self._parse_json(site, resp)
                            except ValueError as exc:
                                # 网宿等 WAF 返回 HTTP 200 HTML 动态质询页：外层捕获后先过浏览器质询拿 Cookie 再整体重试
                                raise _WafChallengeError(page) from exc
                        else:
                            items = self._parse_list(site, resp.text)
                        notices.extend(items)

                        if len(notices) >= cfg.max_items_per_site:
                            break
                        time.sleep(0.3)  # 轻限流，别把人家站点打疼
                return notices[: cfg.max_items_per_site]
            except _WafChallengeError as exc:
                page_no = exc.args[0] if exc.args else 1
                if (
                    attempt == 0
                    and cfg.waf_auto_cookie
                    and host
                    and host not in self._waf_bootstrapped_hosts
                ):
                    self._waf_bootstrapped_hosts.add(host)
                    cookie_str = self._fetch_waf_cookie_via_browser(site)
                    if cookie_str:
                        self._waf_cookie_cache[host] = cookie_str
                        notices = []
                        continue
                raise CrawlError(
                    f"站点[{site.name}]返回非数据响应（疑似触发反爬验证/访问频率限制），第 {page_no} 页接口未返回有效 JSON，请稍后重试",
                    partial=notices,
                ) from exc

    # ------------------------------------------------------ 详情页正文

    def fetch_details(
        self,
        site: SiteConfig,
        notices: list[RawNotice],
        limit: int | None = None,
        budget_seconds: float | None = None,
    ) -> list[str]:
        """给列表页条目补抓详情页正文，返回成功补到正文的 URL 列表。

        只换 content（且新正文要比原来长才换），失败跳过——调用方按汇总记提示。
        `budget_seconds` 为该站本轮详情补抓总时间预算：超预算即停止剩余条目（并打
        `last_detail_budget_exceeded` 标记供流水线写中性 notes），单请求超时也收窄到剩余预算，
        避免「每条卡满 20 秒 × 24 条」把整轮同步请求拖穿 nginx 300 秒超时。
        """
        self.last_detail_budget_exceeded = False
        cfg = self._config.crawler
        if not cfg.detail_enabled or not notices:
            return []
        cap = cfg.detail_max_per_site if limit is None else max(0, limit)
        budget = getattr(cfg, "detail_site_budget_seconds", 45.0) if budget_seconds is None else budget_seconds
        deadline = (time.monotonic() + max(0.0, float(budget))) if budget is not None else None
        headers = self._cookie_headers({"User-Agent": cfg.user_agent, **site.request_headers}, site.list_url)
        done: list[str] = []

        with httpx.Client(
            timeout=cfg.timeout_seconds,
            headers=headers,
            follow_redirects=True,
        ) as client:
            for idx, notice in enumerate(notices[:cap]):
                req_timeout = cfg.timeout_seconds
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if idx and remaining > 0:
                        time.sleep(min(cfg.detail_delay_seconds, remaining))
                        remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self.last_detail_budget_exceeded = True
                        break
                    if remaining < req_timeout:
                        req_timeout = max(1.0, remaining)
                elif idx:
                    time.sleep(cfg.detail_delay_seconds)
                try:
                    if req_timeout != cfg.timeout_seconds:
                        try:
                            resp = client.get(notice.url, timeout=req_timeout)
                        except TypeError:  # 兼容只收 url 参数的简单假客户端
                            resp = client.get(notice.url)
                    else:
                        resp = client.get(notice.url)
                    resp.raise_for_status()
                    text = extract_detail(
                        resp.text, site.detail_selector, cfg.detail_max_chars, site.detail_meta_selector
                    )
                except httpx.HTTPError:
                    continue
                if text and len(text) > len(notice.content):
                    notice.content = text
                    done.append(notice.url)

        return done

    # ------------------------------------------------------ 内部

    @staticmethod
    def _format_map(site: SiteConfig, intent: ParsedIntent, page: int, tz: str = DEFAULT_TZ) -> dict[str, Any]:
        """list_url 模板的占位符取值。缺省的日期给空串，别让 format 炸键。

        start_date_colon / end_date_colon 给「日期用冒号分隔」的接口留的（ccgp 的
        start_time=2026:11:01&timeType=6）。这类接口不接受空值——空参数等于不过滤，
        查询里的时间窗就又退化成「最新 N 条」，所以这里兜底最近 90 天，与其他站点的
        默认口径保持一致。
        """
        start, end = intent.start_date, intent.end_date
        if start is None or end is None:
            today = today_in(tz)
            start = start or today - timedelta(days=DEFAULT_WINDOW_DAYS)
            end = end or today
        return {
            "keyword": quote(intent.keyword or ""),
            "page": page,
            "start_date": intent.start_date.isoformat() if intent.start_date else "",
            "end_date": intent.end_date.isoformat() if intent.end_date else "",
            "start_date_colon": start.strftime("%Y:%m:%d"),
            "end_date_colon": end.strftime("%Y:%m:%d"),
        }

    # ---- html 模式（服务端直出列表页） ----

    def _parse_list(self, site: SiteConfig, html: str) -> list[RawNotice]:
        soup = BeautifulSoup(html, "lxml")
        result: list[RawNotice] = []

        for node in soup.select(site.item_selector)[: self._config.crawler.max_items_per_site]:
            title_node = node.select_one(site.title_selector)
            if not title_node:
                continue
            title = title_node.get_text(strip=True)
            link = title_node.get("href") or ""
            if site.link_selector and site.link_selector != site.title_selector:
                link_node = node.select_one(site.link_selector)
                link = (link_node.get("href") if link_node else "") or link
            if not title or not link:
                continue

            publish_date = ""
            if site.date_selector:
                date_node = node.select_one(site.date_selector)
                if date_node:
                    publish_date = date_node.get_text(strip=True)

            result.append(
                RawNotice(
                    source_code=site.code,
                    source_name=site.name,
                    title=title,
                    url=urljoin(site.base_url, link),
                    publish_date=publish_date,
                    content=node.get_text(" ", strip=True),
                    need_login=site.needs_login,
                )
            )
        return result

    # ---- json 模式（AJAX 数据接口） ----

    def _parse_json(self, site: SiteConfig, resp: httpx.Response) -> list[RawNotice]:
        data = resp.json()
        items = self._walk_path(data, site.json_items_path)
        if not isinstance(items, list):
            return []

        result: list[RawNotice] = []
        for item in items[: self._config.crawler.max_items_per_site]:
            if not isinstance(item, dict):
                continue
            title = str(item.get(site.json_title_field) or "").strip()
            if not title:
                continue

            url = self._build_item_url(site, item)
            if not url:
                continue

            parts = [str(item.get(f) or "").strip() for f in site.json_content_fields]
            content = "；".join(p for p in parts if p)

            result.append(
                RawNotice(
                    source_code=site.code,
                    source_name=site.name,
                    title=title,
                    url=url,
                    publish_date=str(item.get(site.json_date_field) or "").strip(),
                    content=content,
                    need_login=site.needs_login,
                )
            )
        return result

    @staticmethod
    def _walk_path(data: Any, path: str) -> Any:
        """按点号路径取值；路径中遇到 JSON 字符串（接口常见双层封装）自动再解一层。"""
        node = data
        for seg in filter(None, path.split(".")):
            if isinstance(node, dict):
                node = node.get(seg)
            elif isinstance(node, list) and seg.isdigit():
                idx = int(seg)
                node = node[idx] if idx < len(node) else None
            else:
                return None
            if isinstance(node, str):
                stripped = node.strip()
                if stripped.startswith(("{", "[")):
                    try:
                        node = json.loads(stripped)
                    except json.JSONDecodeError:
                        return None
            if node is None:
                return None
        return node

    @staticmethod
    def _build_item_url(site: SiteConfig, item: dict) -> str:
        if site.json_url_field:
            raw = str(item.get(site.json_url_field) or "").strip()
            return urljoin(site.base_url, raw) if raw else ""

        if not site.json_url_template:
            return ""

        def _sub(match: re.Match) -> str:
            field, compact = match.group(1), match.group(2)
            value = str(item.get(field) or "")
            if compact:
                # “2026-11-25” -> “20261125”，用于拼详情页路径
                value = re.sub(r"\W", "", value)
            return value

        path = _PLACEHOLDER_RE.sub(_sub, site.json_url_template)
        return urljoin(site.base_url, path)
