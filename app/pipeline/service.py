"""流水线编排：解析 -> 抓取 -> 清洗 -> 去重 -> 出文档 -> 挂定时。

这个类只做“串流程”，每步的具体实现都在各自模块里，
所以换解析器/抓取器/文档样式，这里一行都不用改。
"""

from __future__ import annotations

import inspect
import logging
import re
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from app.common.errors import BizException, BusyException
from app.common.tz import DEFAULT_TZ, today_in
from app.config import BASE_DIR, DEFAULT_WINDOW_DAYS, AppConfig, SiteConfig
from app.crawler.base import CrawlerClient, CrawlError, LoginRequiredError, PlaywrightUnavailableError
from app.crawler.extract import count_meta_markers
from app.docx_gen.generator import WordDocGenerator
from app.intent.base import IntentParser
from app.judge import judge_text
from app.models import Notice, ParsedIntent, PipelineResult, RawNotice
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.aggregate import group_notices
from app.pipeline.fields import classify_stage, extract_fields, is_deadline_revision, merge_fields
from app.pipeline.dedup import SqliteFingerprintStore
from app.summary.summarizer import rule_summary
from app.schedule.scheduler import TaskScheduler

log = logging.getLogger(__name__)

# 连续失败到这个次数才提醒一次（按整数倍，见 _alert_consecutive_failures）。
FAILURE_ALERT_THRESHOLD = 3

# E1 流程轨道阶段 key：顺序与前端 App.vue 的 PIPE_STEPS 一一对应
PIPELINE_STAGE_KEYS = ("intent", "fetch", "clean", "aggregate", "doc", "push")


def _norm_date(text: str) -> str | None:
    """列表页的日期原文压成 YYYY-MM-DD。

    ccgp 的日期格里塞着「发布日期 + 采购人 + 代理机构」，取第一段日期即可；
    归一化是为了跨站比大小——`2026.11.26` 和 `2026-11-26` 直接比字符串会排错。
    """
    m = re.search(r"(20\d{2})[.\-/年](\d{1,2})[.\-/月](\d{1,2})", text or "")
    if not m:
        return None
    year, month, day = m.groups()
    return f"{year}-{int(month):02d}-{int(day):02d}"


def _window_start(intent: ParsedIntent, tz: str = DEFAULT_TZ) -> date:
    """本轮实际查询的时间窗起点。

    用户说了就按用户说的；没说，抓取侧会兜底回溯 DEFAULT_WINDOW_DAYS 天
    （见 http_client._format_map）。判断「有没有被截断」必须用同一个起点，
    否则「没指定时间」这个窗口最宽、最容易被截断的场景反而一句提醒都没有。
    """
    return intent.start_date or (today_in(tz) - timedelta(days=DEFAULT_WINDOW_DAYS))


def _should_warn_clipped(fetched: int, cap: int, oldest: str | None, window_start: date) -> bool:
    """取满单站上限、且最老一条仍晚于窗口起点 → 窗内更早的公告被挤掉了。"""
    return bool(oldest) and fetched >= cap and oldest > window_start.isoformat()


# 地级市 → 省份（不含「省/市」后缀），用于「安徽省」查询匹配「合肥」地域站、以及反向包含判断
_CITY_TO_PROVINCE = {
    "合肥": "安徽", "芜湖": "安徽", "蚌埠": "安徽", "安庆": "安徽",
    "南京": "江苏", "苏州": "江苏", "无锡": "江苏", "常州": "江苏", "南通": "江苏", "徐州": "江苏",
    "杭州": "浙江", "宁波": "浙江", "温州": "浙江", "绍兴": "浙江", "嘉兴": "浙江", "金华": "浙江",
    "南昌": "江西", "福州": "福建", "厦门": "福建", "泉州": "福建",
    "济南": "山东", "青岛": "山东", "烟台": "山东", "郑州": "河南", "洛阳": "河南",
    "武汉": "湖北", "长沙": "湖北", "石家庄": "河北", "唐山": "河北", "太原": "山西",
    "沈阳": "辽宁", "大连": "辽宁", "长春": "吉林", "哈尔滨": "黑龙江",
    "广州": "广东", "深圳": "广东", "珠海": "广东", "佛山": "广东", "东莞": "广东", "中山": "广东", "惠州": "广东",
    "南宁": "广西", "桂林": "广西", "海口": "海南", "三亚": "海南",
    "成都": "四川", "绵阳": "四川", "贵阳": "贵州", "昆明": "云南",
    "西安": "陕西", "兰州": "甘肃", "西宁": "青海", "银川": "宁夏",
    "乌鲁木齐": "新疆", "拉萨": "西藏", "呼和浩特": "内蒙古",
    "北京": "北京", "上海": "上海", "天津": "天津", "重庆": "重庆",
}


def _norm_region(text: str) -> str:
    r = (text or "").strip()
    if r.endswith("省") or r.endswith("市"):
        r = r[:-1]
    return r


def _site_region(site: SiteConfig) -> str:
    """站点地域归属：优先读配置 region；老配置没写时按名称/域名推断（合肥站→合肥，ccgp/ggzy→全国）。"""
    r = (site.region or "").strip()
    if r:
        return r if r == "全国" else _norm_region(r)
    probe = f"{site.base_url} {site.name}".lower()
    if "hefei" in probe or "合肥" in probe:
        return "合肥"
    if "ccgp" in probe or "ggzy" in probe or "全国" in probe:
        return "全国"
    return ""


def _regions_overlap(site_reg: str, query_reg: str) -> bool:
    """站点地域与查询地域是否相容（同市、省含市、市在省）。"""
    s, q = _norm_region(site_reg), _norm_region(query_reg)
    if not s or not q:
        return False
    if s == q:
        return True
    return _CITY_TO_PROVINCE.get(s) == q or _CITY_TO_PROVINCE.get(q) == s


class PipelineService:
    # 进程内互斥：同一时间只跑一轮。锁放在这里而不是路由层，是因为定时入口（main._run_scheduled）
    # 和接口入口（routes.run_pipeline）都直接调 run()——只在路由层加锁，挡不住「定时任务 + 手动点一次」。
    # 做成类属性：整个进程只有「一条流水线」这个事实，不随实例数变化；uvicorn 默认单 worker，进程内锁即生效。
    _run_lock = threading.Lock()

    def __init__(
        self,
        config: AppConfig,
        parser: IntentParser,
        crawler: CrawlerClient,
        cleaner: RuleCleaner,
        dedup: SqliteFingerprintStore,
        docgen: WordDocGenerator,
        scheduler: TaskScheduler,
        pusher: Any | None = None,
        pushers: list[Any] | None = None,
        summarizer: Any | None = None,
        history: Any | None = None,
        judge_profile: Any | None = None,
    ) -> None:
        self._config = config
        self._parser = parser
        self._crawler = crawler
        self._cleaner = cleaner
        self._dedup = dedup
        self._docgen = docgen
        self._scheduler = scheduler
        # 推送器走鸭子类型（.enabled / .send_digest / .label），换短信/webhook 渠道不用改这里。
        # 多通道并行推送：任一渠道失败只记 warning，不拖累其它渠道与主链路。
        self._pushers: list[Any] = [p for p in (pusher, *(pushers or [])) if p is not None]
        # 摘要器同样鸭子类型（.enabled() / .summarize），失败进 warnings 不阻断
        self._summarizer = summarizer
        # 运行历史（.record），失败只记日志不阻断主链路
        self._history = history
        # 判断层企业画像（judge.enabled 时由 AppContext 加载传入）；读取一律 getattr，
        # 既有测试用 __new__ 绕过装配，不能因为缺属性挂掉
        self._judge_profile = judge_profile
        # E1：进程内只读进度快照（纯内存，不落库、不加业务锁）。执行全链路期间由接口轮询读取。
        self._progress_lock = threading.Lock()
        self._progress: dict[str, Any] = self._empty_progress()

    @staticmethod
    def _empty_progress() -> dict[str, Any]:
        return {
            "running": False,
            "stage": None,
            "step_index": -1,
            "sites_total": 0,
            "sites_done": 0,
            "query": "",
            "started_at": None,
            "elapsed_seconds": 0.0,
        }

    def _ensure_progress(self) -> None:
        """兼容绕过 __init__ 用 __new__ 构造的测试实例：进度字段懒初始化，绝不因缺属性打断流水线。"""
        if getattr(self, "_progress_lock", None) is None:
            self._progress_lock = threading.Lock()
        if getattr(self, "_progress", None) is None:
            self._progress = self._empty_progress()

    def _start_progress(self, query: str) -> None:
        try:
            self._ensure_progress()
            with self._progress_lock:
                self._progress = self._empty_progress()
            self._set_progress("intent", running=True, started_at=time.time(), query=query)
        except Exception:
            log.debug("进度快照初始化忽略异常", exc_info=True)

    def _set_progress(self, stage: str | None, **extra: Any) -> None:
        # 进度只是轨道可视化辅助：任何内部异常都不得外抛影响主流程或占用执行锁
        try:
            self._ensure_progress()
            with self._progress_lock:
                self._progress["stage"] = stage
                self._progress["step_index"] = PIPELINE_STAGE_KEYS.index(stage) if stage in PIPELINE_STAGE_KEYS else -1
                for key, val in extra.items():
                    if key in self._progress:
                        self._progress[key] = val
                if self._progress["running"] and self._progress["started_at"]:
                    self._progress["elapsed_seconds"] = round(time.time() - float(self._progress["started_at"]), 2)
        except Exception:
            log.debug("进度快照更新忽略异常", exc_info=True)

    def progress(self) -> dict[str, Any]:
        """只读进度快照（供 GET /api/pipeline/progress），纯内存不碰库、不抢执行锁。"""
        try:
            self._ensure_progress()
            with self._progress_lock:
                snap = dict(self._progress)
        except Exception:
            snap = self._empty_progress()
        if snap["running"] and snap["started_at"]:
            snap["elapsed_seconds"] = round(time.time() - float(snap["started_at"]), 2)
        return snap

    @staticmethod
    def _normalize_push_mode(push_channels: str | list[str] | None) -> str:
        """S9 订阅级推送模式归一化：""（沿用全局）/ all / email / webhook / none。"""
        if push_channels is None:
            return ""
        if isinstance(push_channels, (list, tuple)):
            vals = {str(x).strip().lower() for x in push_channels if str(x).strip()}
            if not vals or vals == {"none"}:
                return "none" if vals else ""
            has_email = "email" in vals
            has_hook = bool(vals & {"webhook", "feishu", "dingtalk", "group"})
            if has_email and has_hook:
                return "all"
            if has_email:
                return "email"
            if has_hook:
                return "webhook"
            return "all"
        mode = str(push_channels).strip().lower()
        if mode in ("", "all", "email", "webhook", "none"):
            return mode
        raise BizException(f"push_channels 取值无效：{push_channels}", status_code=400)

    @staticmethod
    def _push_mode_label(mode: str) -> str:
        return {
            "all": "邮件+群",
            "email": "仅邮件",
            "webhook": "仅群机器人",
            "none": "只出文档不推送",
        }.get(mode, mode or "默认")

    def parse_only(self, query: str) -> ParsedIntent:
        return self._parser.parse(query, self._config.enabled_sites())

    def run(
        self,
        query: str,
        write_doc: bool = True,
        allow_schedule: bool = True,
        push_channels: str | list[str] | None = None,
    ) -> PipelineResult:
        if not query or not query.strip():
            raise BizException("query 不能为空")
        push_mode = self._normalize_push_mode(push_channels)
        demo_mode = bool(self._config.app.demo_mode)
        if demo_mode and push_mode != "none":
            # 演示沙箱：无论从手动接口还是内部入口进入，demo 下一律不向真实邮箱/群推送
            push_mode = "none"

        # 非阻塞抢锁：抢不到说明上一轮还在跑。锁包住整个执行过程，异常路径也走 finally 释放
        if not PipelineService._run_lock.acquire(blocking=False):
            raise BusyException()
        try:
            if demo_mode:
                # 演示沙箱每轮重置独立账本：A 评委搜过的词 B 评委再搜仍能拿到完整结果与 Word，
                # 本轮内部重复指纹仍由 add() 正常判重；清空的是独立沙箱库（装配层保证非正式库）。
                self._dedup.clear()
            self._start_progress(query.strip())
            return self._run(query.strip(), write_doc, allow_schedule, push_mode)
        finally:
            # 必须先释放执行锁！绝不能让进度清理抛错导致 _run_lock 永久卡死
            PipelineService._run_lock.release()
            self._set_progress(None, running=False)

    def _run(self, query: str, write_doc: bool, allow_schedule: bool, push_mode: str = "") -> PipelineResult:
        intent = self.parse_only(query)
        if not intent.keyword or len(intent.keyword) < 2:
            # 单字“关键词”基本是“看/查/帮”这类动词残渣，宁可报错也不拿去全网搜
            raise BizException(
                "没能从这句话里识别出检索关键词。请写成“时间 + 区域 + 主题 + 招标信息”的形式，"
                "例如：最近3个月的上海充电桩招标信息"
            )

        result = PipelineResult(query=query, intent=intent)
        sites = self._pick_sites(intent)
        self._apply_region_notes(intent, sites, result)
        self._set_progress("fetch", sites_total=len(sites), sites_done=0)

        all_notices: list[Notice] = []
        failed_sites: list[str] = []  # 没抓到的站点：决定「0 新增」这句话该怎么说
        # 每站实抓量 + 日期跨度：提问里写的「最近一个月」是口径，这里才是这批条目真正的覆盖范围
        coverage: list[str] = []
        clipped: list[str] = []  # 条数撞到上限、且没铺到窗口起点的站点
        cap = self._config.crawler.max_items_per_site
        window_start = _window_start(intent, self._config.schedule.timezone)
        # S1：排除词与阶段偏好只作用于「这次查什么」，且在指纹判新之前筛除——
        # 被排除的中标/废标公告不占全局已见指纹，后续不带排除词的查询仍能把它们当新增抓到。
        exclude_kws = [re.sub(r"\s+", "", str(k)) for k in (intent.exclude_keywords or []) if str(k).strip()]
        stage_wants = [str(s).strip() for s in (intent.stage_filter or []) if str(s).strip()]
        filtered_out = 0
        for site_idx, site in enumerate(sites):
            raw_list, failed = self._safe_fetch(site, intent, result)
            if failed:
                failed_sites.append(site.name)
            result.fetched += len(raw_list)
            dates = [d for d in (_norm_date(r.publish_date) for r in raw_list) if d]
            oldest = min(dates) if dates else None
            if dates:
                coverage.append(f"{site.name} {len(raw_list)} 条（{min(dates)} ~ {max(dates)}）")
            # 撞满上限却最老一条还停在窗口内 → 窗内更早的公告被挤掉了，不能让用户以为「就这些」
            if _should_warn_clipped(len(raw_list), cap, oldest, window_start):
                clipped.append(site.name)
            for raw in raw_list:
                notice = self._cleaner.clean(raw)
                if not self._cleaner.is_relevant(notice, intent.keyword):
                    continue
                title_ns = re.sub(r"\s+", "", notice.title)
                if (exclude_kws and any(kw in title_ns for kw in exclude_kws)) or (
                    stage_wants and classify_stage(notice.title) not in stage_wants
                ):
                    filtered_out += 1
                    continue
                all_notices.append(notice)
            self._set_progress("fetch", sites_done=site_idx + 1)

        result.filtered = filtered_out
        if filtered_out:
            parts = []
            if stage_wants:
                parts.append(f"阶段限「{'、'.join(stage_wants)}」")
            if exclude_kws:
                parts.append(f"标题排除「{'、'.join(exclude_kws)}」")
            result.notes.append(
                f"已按查询偏好（{'；'.join(parts)}）筛除 {filtered_out} 条，只影响本次查询、未占用已见指纹"
            )

        if clipped:
            window = (
                f"{intent.start_date.isoformat()} 起"
                if intent.start_date
                else f"未指定时间，按默认最近 {DEFAULT_WINDOW_DAYS} 天查"
            )
            result.notes.append(
                f"{'、'.join(clipped)} 已取满单站上限 {cap} 条（{window}），"
                "窗口内更早的公告未纳入；要看全请缩小时间范围重查，"
                "或调大 config.yaml 的 crawler.max_items_per_site"
            )

        # ---- 去重：新指纹入库，旧指纹计为重复 ----
        self._set_progress("clean")
        fresh: list[Notice] = []
        for notice in all_notices:
            # 判新与入库是同一条 INSERT OR IGNORE：并发 run 不会同时判新而重复出文档、重复推送
            notice.is_new = self._dedup.add(notice.fingerprint, notice.title, notice.url, notice.source_name)
            if notice.is_new:
                fresh.append(notice)

        result.fresh = len(fresh)
        result.deduplicated = len(all_notices) - len(fresh)
        result.items = all_notices
        result.query_stats = self._record_query_stats(intent, all_notices)

        # ---- 正文补抓：只对新增条目、只在本轮真出文档时做（没有落点就不白花时间）----
        if write_doc and fresh:
            self._enrich_details(fresh, sites, result)
        # 关键字段：规则优先，详情补抓后能拿到更多上下文；抽不到就留空。
        # 非新增条目回填库中空缺的字段（老库条目也能进截止提醒）；更正公告明确改期时允许更新截止时间。
        self._set_progress("aggregate")
        changes = self._fill_fields(all_notices, fresh_ids={n.fingerprint for n in fresh})
        if changes:
            brief = "；".join(f"{c['title']}（{c['old']}→{c['new']}）" for c in changes[:3])
            extra = f"等 {len(changes)} 条" if len(changes) > 3 else f"{len(changes)} 条"
            result.notes.append(f"更正公告更新了 {extra}投标截止时间：{brief}")
        # 读侧聚合放在补正文与字段之后：否则页面展开详情只能看到列表摘要、字段全空
        result.groups = group_notices(all_notices)
        # 资格核对汇总：只统计本轮真正跑过初筛的条目；没开启或没补到正文就是空字典
        if self._judge_enabled():
            result.judge_stats = self._judge_stats(all_notices)

        # ---- 出文档：只写增量，没有增量就不产空文档 ----
        if write_doc:
            if fresh:
                fresh_fps = [n.fingerprint for n in fresh]
                # 摘要只在有文档时才做：没有文档就没有落点，白烧 token
                self._set_progress("doc")
                summary = self._summarize(intent, fresh, result)
                doc_ok = False
                path: Path | None = None
                try:
                    path = self._docgen.generate(intent, fresh, summary, coverage)
                    result.doc_path = _display_path(path)
                    doc_ok = True
                    self._safe_dedup("set_doc_ready", fresh_fps, True)
                except Exception as exc:
                    # D5：指纹已原子入库，若 Word 异常直接抛出会导致下轮全变 dup、文档永久丢失。
                    # 捕获异常留在 warnings，doc_ready 保持 0，等用户手动「补推未送达」重新生成并补发。
                    result.doc_path = None
                    result.warnings.append(
                        f"Word 生成失败：{type(exc).__name__}: {exc}（指纹已保留，可稍后点「补推未送达」重试）"
                    )
                    log.exception("Word 生成失败（已保留指纹待补推）")
                # ---- 推送：文档生成成功才按通道送达并逐通道记账（无文档即无新增，天然免打扰） ----
                # S9：push_mode 只控制本轮「发给谁」，不改变全局指纹去重归属
                if doc_ok and path is not None:
                    self._set_progress("push")
                    all_units = self._push_units()
                    if push_mode == "none":
                        # 只出文档不推送：明确标记无需补推，避免未选通道计入投递欠账
                        self._safe_dedup("skip_delivery_tracking", fresh_fps)
                        if self._config.app.demo_mode:
                            result.notes.append("演示模式沙箱：使用每轮独立的临时沙箱账本，不影响正式增量指纹库，且不向外部渠道推送")
                        else:
                            result.notes.append("订阅推送设置：只出 Word 文档不推送（本轮未发送到任何渠道）")
                    else:
                        if push_mode in ("", "all"):
                            units = all_units
                        elif push_mode == "email":
                            units = [u for u in all_units if u[0] == "email"]
                        else:
                            units = [u for u in all_units if u[0] != "email"]
                        for key, label, send_fn in units:
                            try:
                                dest = send_fn(intent, fresh, path, summary)
                                result.pushed_to.append(dest)
                                self._safe_dedup("mark_channels_pushed", fresh_fps, key)
                            except Exception as exc:
                                result.warnings.append(f"{label}推送失败：{exc}")
                        skipped_keys = {u[0] for u in all_units} - {u[0] for u in units}
                        for skipped_key in skipped_keys:
                            # 本轮订阅明确不选的通道视为「已按设置处理」，不进入补推欠账
                            self._safe_dedup("mark_channels_pushed", fresh_fps, skipped_key)
                        if push_mode in ("email", "webhook") and not units:
                            result.notes.append(
                                f"订阅通道设置为「{self._push_mode_label(push_mode)}」，但对应推送渠道未启用，本轮未推送"
                            )
            elif failed_sites:
                # 有站点没抓到时，「0 新增」不等于「今天没有新公告」，必须把话说全
                result.failures.append(
                    f"本轮 0 新增，但 {len(failed_sites)} 个站点没抓到（{'、'.join(failed_sites)}），"
                    "结果不完整，不能据此判断今天没有新公告"
                )
            else:
                # 0 新增是增量语义的正常结果，不是故障：走中性提示，别用告警色吓人
                result.notes.append("本轮无新增条目，未生成文档（增量推送语义）")
        elif fresh:
            # 用户明确只看不产文档（write_doc=False）：新指纹不制造「未送达」补推欠账
            self._safe_dedup("skip_delivery_tracking", [n.fingerprint for n in fresh])

        # ---- 定时：原话带频率才注册 ----
        if allow_schedule and intent.cron:
            result.scheduled_job = self._scheduler.add(result.query, intent.cron)

        log.info(
            "pipeline done query=%s fetched=%d fresh=%d dup=%d doc=%s",
            result.query, result.fetched, result.fresh, result.deduplicated, result.doc_path,
        )
        self._record_history(result, total_sites=len(sites), failed_sites=len(failed_sites))
        return result

    def record_event(self, query: str, status: str, error: str | None = None) -> None:
        """没走到 run() 的轮次也要留痕（撞锁跳过、整轮异常）。

        这些情况原本只进 log，历史表里没有记录——用户侧看到的就是「今天什么都没有」，
        与「站点全挂」长得一模一样。留一条 status 至少能让页面和 health 说清是谁。
        """
        if self._history is None:
            return
        try:
            self._history.record(
                query=query,
                keyword="",
                region=None,
                fetched=0,
                fresh=0,
                deduplicated=0,
                has_doc=False,
                parser="",
                warnings=0,
                status=status,
                error=error,
            )
        except Exception:
            log.exception("运行历史记录失败（不影响主链路）")
            return
        if status == "failed":
            self._alert_consecutive_failures()

    def _record_history(self, result: PipelineResult, total_sites: int, failed_sites: int) -> None:
        if self._history is None:
            return
        # 全站皆没抓到 = 这一轮什么也没拿到，与「部分站缺失」不是一回事，界面上要分开
        if failed_sites and failed_sites >= total_sites:
            status = "failed"
        elif failed_sites:
            status = "partial"
        else:
            status = "ok"
        try:
            self._history.record(
                query=result.query,
                keyword=result.intent.keyword,
                region=result.intent.region,
                fetched=result.fetched,
                fresh=result.fresh,
                deduplicated=result.deduplicated,
                has_doc=result.doc_path is not None,
                parser=result.intent.parser,
                # 历史里的「告警数」口径：降级告警 + 站点失败都算
                warnings=len(result.warnings) + len(result.failures),
                status=status,
                error=(result.failures[0] if result.failures else None),
                result=result.to_dict(),
            )
        except Exception:
            log.exception("运行历史记录失败（不影响主链路）")
            return
        if status == "failed":
            self._alert_consecutive_failures()

    def _alert_consecutive_failures(self) -> None:
        """连续失败到阈值才破一次「免打扰」。

        单次失败很可能是站点抽风，天天报会让人把提醒关掉；但连续 N 次没人知道就等于没在跑。
        所以按 N 的整数倍提醒，既不吵也不至于无声。
        """
        if self._history is None:
            return
        try:
            streak = self._history.consecutive_failures()
        except Exception:
            log.exception("读取连续失败次数失败")
            return
        if streak <= 0 or streak % FAILURE_ALERT_THRESHOLD != 0:
            return
        text = (
            f"连续 {streak} 次运行失败，已经 {streak} 轮没有产出任何公告。\n"
            "常见原因：目标站点改版或 WAF 拦截、网络不可用、浏览器内核缺失。\n"
            "请打开首页查看最近一轮的 warnings 与 failures。"
        )
        for pusher in self._pushers:
            if not getattr(pusher, "enabled", False):
                continue
            send_alert = getattr(pusher, "send_alert", None)
            if send_alert is None:
                continue
            try:
                send_alert("连续运行失败", text)
            except Exception as exc:
                log.warning("失败告警发送失败：%s", exc)

    # ------------------------------------------------------ 投递追踪与手动补推（D5）

    def _push_units(self) -> list[tuple[str, Any, Any]]:
        """展开当前启用的推送单元，返回 (通道 key, 展示 label, send_digest 可调用对象) 三元组。

        WebhookPusher 拆成单个群机器人通道（feishu / dingtalk 各自独立记账与重试，避免飞书失败拖死钉钉）；
        其它鸭子类型推送器（邮件、测试假推送器）各自作为独立单元。
        """
        units: list[tuple[str, str, Any]] = []
        for idx, pusher in enumerate(getattr(self, "_pushers", []) or []):
            channels = getattr(pusher, "channels", None)
            if isinstance(channels, list):
                for ch in channels:
                    if getattr(ch, "enabled", False) and hasattr(ch, "send_digest"):
                        units.append((str(ch.kind), str(ch.label), ch.send_digest))
                continue
            if not getattr(pusher, "enabled", False):
                continue
            send_fn = getattr(pusher, "send_digest", None)
            if send_fn is None:
                continue
            label = str(getattr(pusher, "label", "") or "")
            explicit_key = getattr(pusher, "channel_key", None)
            if explicit_key:
                key = str(explicit_key)
            elif label in ("邮件", "email") or type(pusher).__name__ == "EmailPusher":
                key = "email"
            elif label in ("群机器人", "webhook") or type(pusher).__name__ == "WebhookPusher":
                key = "webhook"
            else:
                key = label or ("email" if idx == 0 else f"channel_{idx}")
            units.append((key, label or key, send_fn))
        return units

    def pending_delivery_summary(self) -> dict:
        """给 health 的只读汇总；记账存储异常时不拖垮 health。"""
        try:
            keys = [key for key, _, _ in self._push_units()]
            return self._dedup.pending_delivery_summary(keys)
        except Exception:
            log.exception("读取待补推汇总失败")
            return {"items": 0, "by_channel": {}, "hours": 72}

    def retry_undelivered(self, hours: int = 72) -> dict[str, Any]:
        """手动补推近 `hours` 小时内未完整送达的条目（不清指纹，每个通道只补自己没发成功的条目）。

        与 `run()` 共用进程内互斥锁：全链路正在跑时拒绝并发补推，抛 `BusyException`（接口层转 409）。
        补推重发使用「本次用库存正文与字段重新生成的 Word」，不额外调用模型摘要（避免补推再烧 token、
        也不因模型超时拖慢补推）；推送成功后才把该通道记入 `pushed_channels`。
        """
        if not PipelineService._run_lock.acquire(blocking=False):
            raise BusyException()
        try:
            units = self._push_units()
            channel_keys = [key for key, _, _ in units]
            if not units:
                msg = "当前没有已启用的推送渠道，无法补推（请先在 secrets.yaml 配置邮件或群机器人）"
                return {
                    "retried_items": 0, "sent_to": [], "failed": [], "doc_path": None,
                    "remaining_items": 0, "message": msg,
                }
            rows = self._dedup.list_pending_delivery(channel_keys, hours=hours)
            if not rows:
                msg = f"近 {hours} 小时内没有待补推的条目"
                return {
                    "retried_items": 0, "sent_to": [], "failed": [], "doc_path": None,
                    "remaining_items": 0, "message": msg,
                }

            notices = [
                Notice(
                    source_code=self._site_code_for(r["url"], r["source"]),
                    source_name=r["source"],
                    title=r["title"],
                    url=r["url"],
                    publish_date=r["publish_date"],
                    content=r["content"],
                    fingerprint=r["fingerprint"],
                    is_new=True,
                    fields=dict(r["fields"] or {}),
                )
                for r in rows
            ]
            intent = ParsedIntent(raw_query="手动补推未送达公告", keyword="补推公告")
            try:
                path = self._docgen.generate(intent, notices)
            except Exception as exc:
                log.exception("补推文档生成失败")
                raise BizException(f"补推 Word 重新生成失败：{type(exc).__name__}: {exc}（未清除任何指纹）") from exc

            self._safe_dedup("set_doc_ready", [n.fingerprint for n in notices], True)
            sent_to: list[str] = []
            failed: list[str] = []
            for key, label, send_fn in units:
                targets = [
                    n for r, n in zip(rows, notices) if key in r["pending_channels"]
                ]
                if not targets:
                    continue
                try:
                    dest = send_fn(intent, targets, path, None)
                    sent_to.append(str(dest or label))
                    self._safe_dedup("mark_channels_pushed", [n.fingerprint for n in targets], key)
                except Exception as exc:
                    failed.append(f"{label}补推失败：{exc}")
                    log.warning("手动补推通道失败(%s): %s", label, exc)

            remaining = self._dedup.pending_delivery_summary(channel_keys, hours=hours)["items"]
            if sent_to and not failed and remaining == 0:
                message = f"补推完成：已送达 {len(sent_to)} 个通道，涉及 {len(rows)} 条待补公告，指纹未清除"
            elif sent_to and failed:
                message = f"部分补推成功（{len(sent_to)} 个通道已送达），仍有 {remaining} 条待补：{'；'.join(failed)}"
            else:
                message = f"补推仍未成功（剩余 {remaining} 条待补），可检查推送配置后再次点击：{'；'.join(failed)}"
            return {
                "retried_items": len(rows),
                "sent_to": sent_to,
                "failed": failed,
                "doc_path": _display_path(path),
                "remaining_items": remaining,
                "message": message,
            }
        finally:
            PipelineService._run_lock.release()

    def regenerate_from_snapshot(self, snapshot: dict) -> str:
        """S10：用历史快照重新导出一份 Word，供原文文件被清理/换机后补一份。

        只读快照重建，不抓站、不碰指纹、不推送、不写历史记录——
        重新导出是「照着存档再抄一份」，不能反过来改变任何运行状态。
        """
        notices = _notices_from_snapshot(snapshot)
        if not notices:
            raise BizException("这一轮没有可导出的公告条目（快照为空）", status_code=404)
        intent = _intent_from_snapshot(snapshot.get("intent") or {})
        try:
            path = self._docgen.generate(intent, notices, snapshot.get("summary"))
        except Exception as exc:
            log.exception("历史快照重新导出失败")
            raise BizException(f"重新导出 Word 失败：{type(exc).__name__}: {exc}") from exc
        return _display_path(path)

    def _site_code_for(self, url: str, source_name: str) -> str:
        for s in self._config.enabled_sites():
            if source_name and s.name == source_name:
                return s.code
            if s.base_url and url.startswith(s.base_url.rstrip("/")):
                return s.code
        return ""

    def _safe_dedup(self, method_name: str, *args: Any) -> None:
        """投递记账失败只记日志、绝不把已经跑完的主链路搞崩（兼容只实现旧接口的假 dedup）。"""
        fn = getattr(getattr(self, "_dedup", None), method_name, None)
        if not callable(fn):
            return
        try:
            fn(*args)
        except Exception:
            log.exception("投递状态记账失败（不影响主链路）method=%s", method_name)

    # ------------------------------------------------------ 内部

    def _fill_fields(
        self, notices: list[Notice], fresh_ids: set[str] | None = None
    ) -> list[dict[str, str]]:
        """抽取关键字段并落库，返回被更正公告改期的记录（[{title, old, new}]）。

        - 新增条目：照旧合并并写入指纹表；
        - 非新增条目：只补库存 `fields_json` 里空缺的键（旧值不覆盖），解决 v1.6.0 前老指纹字段为空、
          永远进不了截止提醒的问题；补抓优先借用库存里更长的正文，不额外发网络请求；
        - 例外：明确「更正/延期」且正文给出新截止时间的公告，允许覆盖库存 deadline 并记录变更。
        """
        try:
            stored_map = self._dedup.get_meta_many([n.fingerprint for n in notices])
        except Exception:
            log.exception("读取已存关键字段失败（按无缓存处理）")
            stored_map = {}
        changes: list[dict[str, str]] = []

        for notice in notices:
            is_fresh = fresh_ids is None or notice.fingerprint in fresh_ids
            if is_fresh:
                notice.fields = merge_fields(notice.fields, extract_fields(notice.title, notice.content))
                try:
                    self._dedup.update_meta(notice.fingerprint, notice.publish_date, notice.content, notice.fields)
                except Exception:
                    log.exception("关键字段回填失败（不影响主链路）fp=%s", notice.fingerprint)
                continue

            stored = stored_map.get(notice.fingerprint) or {}
            stored_fields = stored.get("fields") or {}
            stored_content = stored.get("content") or ""
            # 非新增通常只有列表摘要；若指纹表里已存了此前补抓过的更长正文，用更长正文抽字段
            text_for_extract = stored_content if len(stored_content) > len(notice.content or "") else (notice.content or "")
            extracted = extract_fields(notice.title, text_for_extract)
            merged = merge_fields(stored_fields, merge_fields(notice.fields, extracted))

            dirty = any(v and not stored_fields.get(k) for k, v in merged.items())
            old_deadline = str(stored_fields.get("deadline") or "")
            new_deadline = str(extracted.get("deadline") or "")
            if (
                old_deadline
                and new_deadline
                and new_deadline != old_deadline
                and is_deadline_revision(notice.title, text_for_extract)
            ):
                merged["deadline"] = new_deadline
                dirty = True
                changes.append({"title": notice.title, "old": old_deadline, "new": new_deadline})

            use_content = stored_content if len(stored_content) >= len(notice.content or "") else (notice.content or "")
            if use_content and not stored_content:
                dirty = True
            notice.fields = merged
            if dirty:
                try:
                    self._dedup.update_meta(
                        notice.fingerprint,
                        stored.get("publish_date") or notice.publish_date or "",
                        use_content,
                        merged,
                    )
                except Exception:
                    log.exception("老指纹关键字段回填失败（不影响主链路）fp=%s", notice.fingerprint)
        return changes

    def _summarize(self, intent: ParsedIntent, fresh: list[Notice], result: PipelineResult) -> dict | None:
        """摘要失败不阻断：模型/网络问题只进 warnings，文档照常出。

        S11：模型未启用、被关掉或调用失败时，改用规则速览顶上（mode="rule"）。
        没有 LLM key 的离线 exe 与演示评委也能看到「哪几条字段最全」，
        而不是整片速览直接消失；规则速览只摆原文抽到的字段，不写模型式理由与风险。
        """
        if self._summarizer is not None and self._summarizer.enabled():
            try:
                summary = self._summarizer.summarize(intent, fresh)
                result.summary = summary
                return summary
            except Exception as exc:
                result.warnings.append(f"摘要未生成：{exc}（已改用规则速览）")
        fallback = rule_summary(fresh)
        if fallback is not None:
            result.summary = fallback
        return fallback

    def _pick_sites(self, intent: ParsedIntent) -> list[SiteConfig]:
        enabled = self._config.enabled_sites()
        if not enabled:
            raise BizException("config.yaml 里没有启用任何站点")
        if intent.sites:
            picked = [s for s in enabled if s.code in intent.sites]
            if not picked:
                raise BizException(f"指定的站点不存在或未启用：{intent.sites}")
            return picked

        # 区域一致性：用户没点名站点但写了区域词时，优先只用地域匹配的专属站（如「合肥」或「安徽省」→ 合肥站）。
        # 若没有任何匹配的地域专属站：有全国通用站则交给全国站并在 notes 明示口径；
        # 连全国通用站也没有（如离线包只开合肥两站）→ 直接拒绝抓站，不产出「标上海、出合肥公告」的错位结果。
        if intent.region:
            specific = [s for s in enabled if _site_region(s) not in ("", "全国")]
            matched = [s for s in specific if _regions_overlap(_site_region(s), intent.region)]
            if matched:
                return matched
            if specific:
                nationwide = [s for s in enabled if s not in specific]
                if nationwide:
                    return nationwide
                covered = sorted({_site_region(s) for s in specific if _site_region(s)})
                example_region = covered[0] if covered else "合肥"
                raise BizException(
                    f"识别到区域「{intent.region}」，但当前启用站点（{'、'.join(s.name for s in specific)}）"
                    f"仅覆盖「{'、'.join(covered)}」，没有覆盖该区域的站点。"
                    "本轮未抓站、未写指纹。请改用已覆盖区域（例如："
                    f"最近1个月的{example_region}服务器采购公告），或在 config.yaml 中为该区域启用对应站点。"
                )
        return enabled

    @staticmethod
    def _apply_region_notes(intent: ParsedIntent, sites: list[SiteConfig], result: PipelineResult) -> None:
        """把区域词到底参与了过滤还是仅作标注写进 notes，不靠用户猜。"""
        if not intent.region or not sites:
            return
        sregs = sorted({_site_region(s) for s in sites})
        has_specific = any(r not in ("", "全国") for r in sregs)
        if intent.sites:
            if not all(r == "全国" or _regions_overlap(r, intent.region) for r in sregs):
                result.notes.append(
                    f"您指定了站点，区域「{intent.region}」仅作意图标注、未参与站点检索过滤，请核对公告地域"
                )
        elif has_specific:
            matched_regs = [r for r in sregs if r not in ("", "全国")]
            if _norm_region(matched_regs[0]) != _norm_region(intent.region):
                result.notes.append(
                    f"区域「{intent.region}」已匹配其下辖/所属地域专属站点（{'、'.join(matched_regs)}），仅抓取地域相符站点"
                )
        else:
            result.notes.append(
                f"当前启用站点为全国性站点（列表接口未按区域参数过滤），区域「{intent.region}」为意图标注，请核对公告地域"
            )

    def _record_query_stats(self, intent: ParsedIntent, matched_notices: list[Notice]) -> dict[str, int]:
        """写按查询命中统计（读侧视图，不改全局指纹判新）；老假 dedup 无此方法时静默跳过。"""
        fn = getattr(getattr(self, "_dedup", None), "record_query_hits", None)
        if not callable(fn):
            return {}
        exclude_kws = sorted({re.sub(r"\s+", "", str(k)) for k in (intent.exclude_keywords or []) if str(k).strip()})
        stage_wants = sorted({str(s).strip() for s in (intent.stage_filter or []) if str(s).strip()})
        query_key = "|".join([
            intent.keyword or "",
            intent.region or "",
            intent.time_range_text or "",
            ",".join(exclude_kws),
            ",".join(stage_wants),
        ])
        try:
            stats = fn(query_key, [n.fingerprint for n in matched_notices])
            return {**stats, "fresh_global": sum(1 for n in matched_notices if n.is_new)} if isinstance(stats, dict) else {}
        except Exception:
            log.exception("按查询命中统计写入失败（不影响主链路）")
            return {}

    def _enrich_details(self, fresh: list[Notice], sites: list[SiteConfig], result: PipelineResult) -> None:
        """对新增条目补抓详情页正文：按站点分组、每站限量与总时间预算、失败只记一条汇总。"""
        fetch_details = getattr(self._crawler, "fetch_details", None)
        if fetch_details is None or not self._config.crawler.detail_enabled or not fresh:
            return

        cfg = self._config.crawler
        budget = float(getattr(cfg, "detail_site_budget_seconds", 45.0) or 45.0)
        # 老测试/外部自定义爬虫可能只有 (site, notices, limit) 签名：检测到支持 budget_seconds 才透传
        supports_budget = False
        try:
            params = inspect.signature(fetch_details).parameters
            supports_budget = "budget_seconds" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_budget = False

        site_map = {s.code: s for s in sites}
        groups: dict[str, list[Notice]] = {}
        for notice in fresh:
            groups.setdefault(notice.source_code, []).append(notice)

        attempted = 0
        done = 0
        for code, group in groups.items():
            site = site_map.get(code)
            if site is None:
                continue
            # 预算优先给「列表页摘要极短」的条目：它们从详情补抓里获益最大；
            # 摘要已经很长的条目即便超预算也损失有限（2026-12-01 基线实测 195 字短条都在预算外）
            cap = min(len(group), cfg.detail_max_per_site)
            ordered = sorted(group, key=lambda n: len(n.content))
            t0 = time.monotonic()
            try:
                if supports_budget:
                    urls = fetch_details(site, ordered, cap, budget_seconds=budget)
                else:
                    urls = fetch_details(site, ordered, cap)
            except PlaywrightUnavailableError as exc:  # 轻量版不含浏览器：提示而非告警
                result.notes.append(exc.short)
                continue
            except Exception as exc:  # 单站详情失败不影响主链路
                attempted += cap
                result.warnings.append(f"站点[{site.name}]详情页抓取失败：{type(exc).__name__}: {exc}")
                continue
            elapsed = time.monotonic() - t0
            urls = list(urls or [])
            # 超预算停止属于「防拖垮整轮的主动控时」，不进橙色告警，只写中性 notes 说明多少条沿用摘要
            budget_hit = bool(getattr(self._crawler, "last_detail_budget_exceeded", False)) or (
                elapsed >= budget and len(urls) < cap
            )
            if budget_hit:
                missed_here = max(0, cap - len(urls))
                attempted += len(urls)
                result.notes.append(
                    f"站点[{site.name}]详情补抓达时间预算（{budget:g}秒），"
                    f"{missed_here}/{cap} 条未补详情、沿用列表摘要"
                )
            else:
                attempted += cap
            if not urls:
                continue
            hit = set(urls)
            suspect = 0
            for notice in group:
                if notice.url in hit:
                    # 清洗前先量「抓到外层容器」的症状：清洗会把「打印本页」这类样板行整行剔掉，
                    # 剔完就只剩一堆元数据字段，看着像正文，也没法再判断是抽取退化了。
                    # 只量正文段（【公告概要】是刻意追加的元数据尾注，不算选择器失效）
                    if count_meta_markers(notice.content.split("【公告概要】", 1)[0]):
                        suspect += 1
                    # 字段抽取要在截断前做：预算/截止时间常靠前，但可能落在 600 字之后
                    notice.fields = merge_fields(notice.fields, extract_fields(notice.title, notice.content))
                    # 资格条款初筛同样必须在截断前：资格要求常落在正文中后段，截完就没了
                    self._apply_judge(notice, result)
                    # 正文同样过去广告与统一截断，保证文档与摘要口径一致
                    notice.content = self._cleaner.clean_block(notice.content)
            done += len(urls)
            # 选择器失效的兜底告警：正常情况下正文容器里没有这些样板行，
            # 多数条目都带上就说明抽取退回了外层容器（标题＋公告概要＋正文），
            # 文档会照常生成但正文变成元数据块——不能让它安静地发生。
            if suspect and suspect >= max(2, len(urls) // 2):
                result.warnings.append(
                    f"站点[{site.name}]详情正文 {suspect}/{len(urls)} 条带站点元数据样板行"
                    f"（公告概要／打印本页等），疑似 detail_selector 未命中、已退回外层容器；"
                    f"这批正文可能是公告概要块而非正文，请核对该站 config.yaml 的 detail_selector"
                    f"是否仍指向纯正文容器"
                )

        result.detail_fetched = done
        missed = attempted - done
        if attempted and missed:
            result.warnings.append(f"详情页正文补全 {done}/{attempted} 条，其余沿用列表页摘要")

    def _judge_enabled(self) -> bool:
        cfg = getattr(self._config, "judge", None)
        return bool(cfg is not None and getattr(cfg, "enabled", False))

    def _apply_judge(self, notice: Notice, result: PipelineResult) -> None:
        """资格条款规则初筛（阶段一，纯规则不调模型）：异常只警告一次，绝不阻断主链路。

        画像缺失时 judge_text 自身就会退化为「只抽要求不判断」，无需在这里再分支。
        """
        if not self._judge_enabled() or notice.judge is not None or not (notice.content or "").strip():
            return
        try:
            notice.judge = judge_text(
                notice.content,
                getattr(self, "_judge_profile", None),
                limit=self._config.judge.max_items_per_notice,
            )
        except Exception as exc:
            notice.judge = None
            msg = f"资格核对未完成：{type(exc).__name__}: {exc}（不影响本次抓取与文档）"
            if msg not in result.warnings:
                result.warnings.append(msg)
            log.exception("资格条款初筛失败（不影响主链路）")

    def _judge_stats(self, notices: list[Notice]) -> dict[str, Any]:
        """汇总资格初筛情况：核了几条公告、几条资格要求、三档结论各多少。"""
        judged = clauses = passed = likely = risk = 0
        for n in notices:
            j = n.judge
            if not j:
                continue
            judged += 1
            clauses += int(j.get("total") or 0)
            summary = j.get("summary") or {}
            passed += int(summary.get("规则明确符合", 0) or 0)
            likely += int(summary.get("倾向符合（需人工核对）", 0) or 0)
            risk += int(summary.get("不满足风险或待人工核实", 0) or 0)
        profile = getattr(self, "_judge_profile", None)
        return {
            "notices": judged,
            "clauses": clauses,
            "pass": passed,
            "likely": likely,
            "risk": risk,
            "profile": profile.name if profile else "",
        }

    def _safe_fetch(
        self, site: SiteConfig, intent: ParsedIntent, result: PipelineResult
    ) -> tuple[list[RawNotice], bool]:
        """抓单站，返回 (条目, 是否失败)。失败不拖垮整轮，但调用方必须知道这一站没抓到。

        这一站没抓到 = 本轮结论不完整，一律进 failures（与「功能降级」的 warnings 分开）。
        """
        try:
            return self._crawler.fetch(site, intent), False
        except LoginRequiredError as exc:
            result.failures.append(str(exc))
            return [], True
        except PlaywrightUnavailableError as exc:  # 形态差异不等于故障，不计入失败站点
            result.notes.append(exc.short)
            return [], False
        except CrawlError as exc:  # 消息本身已是面向用户的完整句子（含站点名与原因）
            partial = list(exc.partial)
            if partial:
                result.failures.append(f"{exc}——已抓到的 {len(partial)} 条仍计入本轮，其余缺失")
            else:
                result.failures.append(f"{exc}——该站本轮没有抓到任何条目")
            return partial, True
        except Exception as exc:  # 单站失败不拖垮整轮
            result.failures.append(f"站点[{site.name}]抓取失败：{type(exc).__name__}: {exc}")
            return [], True


def _display_path(path: Path) -> str:
    """接口里返回相对运行根目录的路径，避免把本机绝对路径暴露给前端。"""
    try:
        return path.relative_to(BASE_DIR).as_posix()
    except ValueError:
        return path.name


def _intent_from_snapshot(data: dict) -> ParsedIntent:
    """从历史快照的 intent 字典还原解析结果；日期字符串转回 date，坏值当没填。"""
    kw = {k: v for k, v in data.items() if k in ParsedIntent.__dataclass_fields__}
    for key in ("start_date", "end_date"):
        value = kw.get(key)
        if isinstance(value, str):
            try:
                kw[key] = date.fromisoformat(value)
            except ValueError:
                kw[key] = None
    kw.setdefault("raw_query", "")
    return ParsedIntent(**kw)


def _notices_from_snapshot(snapshot: dict) -> list[Notice]:
    """从快照的 items 还原条目；缺标题或链接的脏数据直接跳过，不生成半截文档。"""
    allowed = set(Notice.__dataclass_fields__)
    out: list[Notice] = []
    for raw in snapshot.get("items") or []:
        if not isinstance(raw, dict) or not raw.get("title") or not raw.get("url"):
            continue
        out.append(Notice(**{k: v for k, v in raw.items() if k in allowed}))
    return out
