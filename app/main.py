"""应用装配：所有组件在这里组装一次，路由只取不建。

依赖注入用的是“显式构造”而不是一堆 @Bean / Depends：
项目就六七个组件，一眼能看出谁依赖谁，比框架魔法更好维护。
"""

from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from logging.handlers import RotatingFileHandler, TimedRotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app.api.routes import router
from app.common.errors import BizException, BusyException
from app.common.tz import today_in
from app.config import (
    BASE_DIR,
    RESOURCE_ROOT,
    AppConfig,
    credential_source,
    load_config,
    run_secrets_housekeeping,
)
from app.crawler.registry import build_crawler
from app.docx_gen.generator import WordDocGenerator
from app.intent.base import IntentParser
from app.intent.hybrid_parser import HybridIntentParser
from app.intent.llm_parser import LlmIntentParser
from app.intent.rule_parser import RuleIntentParser
from app.pipeline.cleaner import RuleCleaner
from app.pipeline.dedup import SqliteFingerprintStore
from app.pipeline.history import SqliteRunHistory
from app.pipeline.fields import brief_fields
from app.pipeline.service import PipelineService
from app.push.emailer import EmailPusher
from app.push.webhook import WebhookPusher
from app.schedule.scheduler import TaskScheduler
from app.schedule.store import SqliteJobStore
from app.summary.summarizer import NoticeSummarizer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)


_FILE_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s | %(message)s"
# 源码/Docker 文件日志保留天数（按天滚动，含当前文件最多 1 + 7 份）
TIMED_LOG_BACKUP_DAYS = 7


def _build_timed_log_handler(target: Path, backup_days: int = TIMED_LOG_BACKUP_DAYS) -> TimedRotatingFileHandler:
    """按天午夜滚动、只保留最近 backup_days 天的文件 handler（跨天日志必须带完整年月日）。"""
    handler = TimedRotatingFileHandler(
        target, when="midnight", interval=1, backupCount=backup_days, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter(_FILE_LOG_FORMAT))
    return handler


def _setup_file_logging() -> Path | None:
    """日志落盘分两种形态，均幂等（重复调用不会挂第二个写同一文件的 handler）：

    1. exe 形态（sys.frozen）：没有控制台，默认落 exe 旁 data/app.log，按大小滚（2MB×3）；
    2. 源码 / Docker 形态：默认只输出 stdout/stderr 由终端或容器 json-file 接管；
       显式设环境变量 BIDAGENT_FILE_LOG=1（或 true/yes/on）时，额外落
       BIDAGENT_LOG_FILE 指定路径（默认 data/logs/app.log），按天滚动保留 7 天。
       Docker 里 data 目录已挂载到宿主机，开启后重启容器日志仍在。
    目录不可写时静默放弃，日志不该把主流程拖死。
    """
    is_frozen = bool(getattr(sys, "frozen", False))
    env_log = os.environ.get("BIDAGENT_FILE_LOG", "").strip().lower() in ("1", "true", "yes", "on")
    if not is_frozen and not env_log:
        return None
    try:
        if is_frozen:
            target = BASE_DIR / "data" / "app.log"
        else:
            custom = os.environ.get("BIDAGENT_LOG_FILE", "").strip()
            target = Path(custom) if custom else BASE_DIR / "data" / "logs" / "app.log"
        target.parent.mkdir(parents=True, exist_ok=True)
        # 幂等：重复调用不该挂第二个 handler，否则每条日志都写两遍
        if any(getattr(h, "baseFilename", None) == str(target) for h in logging.getLogger().handlers):
            return target
        if is_frozen:
            handler = RotatingFileHandler(
                target, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8", delay=True
            )
            handler.setFormatter(logging.Formatter(_FILE_LOG_FORMAT))
        else:
            handler = _build_timed_log_handler(target)
        logging.getLogger().addHandler(handler)
        return target
    except Exception:  # 只读目录、权限不足
        return None


LOG_FILE = _setup_file_logging()
log = logging.getLogger("bidagent")


def _format_reminder_item_line(days: int, title: str) -> str:
    """S7：T-0（days=0）写「今天截止」，其余写「还有 N 天截止」。"""
    if days == 0:
        return f"· 今天截止：{title}"
    return f"· 还有 {days} 天截止：{title}"


def _format_reminder_lines(chosen: list[tuple[int, dict]]) -> list[str]:
    from app.pipeline.fields import brief_fields

    lines = ["以下公告即将到投标截止时间，请留意："]
    for days, r in chosen:
        lines.append(_format_reminder_item_line(days, r["title"]))
        brief = brief_fields(r.get("fields") or {})
        if brief:
            lines.append(f"  {brief}")
        lines.append(f"  来源：{r['source'] or '—'}")
        lines.append(f"  链接：{r['url']}")
    return lines


def _send_text_alert(pusher, title: str, text: str, subject_prefix: str = "") -> None:
    """调用推送器的纯文本提醒接口；若支持 subject_prefix（正式推送器）则传入避免误标「运行异常」。"""
    import inspect

    send_alert = getattr(pusher, "send_alert")
    try:
        params = inspect.signature(send_alert).parameters.values()
        accepts_prefix = "subject_prefix" in inspect.signature(send_alert).parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params
        )
    except (TypeError, ValueError):
        accepts_prefix = False
    if accepts_prefix:
        send_alert(title, text, subject_prefix=subject_prefix)
    else:
        send_alert(title, text)


class AppContext:
    """运行时容器：一个实例串起全部模块。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.parser: IntentParser = self._build_parser(config)
        self.crawler = build_crawler(config)
        self.cleaner = RuleCleaner(config)
        self.dedup = SqliteFingerprintStore(config.db_path(), tz=config.schedule.timezone)
        # 演示沙箱账本：demo 下 pipeline 用独立指纹库，且每轮开跑前自动清空（每轮都是完整新体验）。
        # 评委之间互不因「上一个人搜过同词」被判成 0 新增，也绝不污染正式增量指纹库。
        if config.app.demo_mode:
            sandbox_path = config.db_path().with_name("demo_sandbox_fingerprints.db")
            # 不 unlink 文件：Windows 下旧进程刚退出、句柄尚未释放时 unlink 会抛 WinError 32 导致启动即退出。
            # 改为复用同一 SQLite 文件（busy_timeout 兜底），再用 SQL clear() 清空残留，启动账本为空的语义不变。
            self._demo_dedup: SqliteFingerprintStore | None = SqliteFingerprintStore(
                sandbox_path, tz=config.schedule.timezone
            )
            self._demo_dedup.clear()
        else:
            self._demo_dedup = None
        self.jobstore = SqliteJobStore(config.db_path(), tz=config.schedule.timezone)
        self.docgen = WordDocGenerator(config)
        self.scheduler = TaskScheduler(config, self.jobstore)
        self.pusher = EmailPusher(config)
        self.webhook = WebhookPusher(config)
        self.summarizer = NoticeSummarizer(config)
        self.history = SqliteRunHistory(config.db_path())
        self.judge_profile = self._load_judge_profile(config)
        self.pipeline = PipelineService(
            config=config,
            parser=self.parser,
            crawler=self.crawler,
            cleaner=self.cleaner,
            dedup=self._demo_dedup or self.dedup,
            docgen=self.docgen,
            scheduler=self.scheduler,
            pusher=self.pusher,
            pushers=[self.webhook],
            summarizer=self.summarizer,
            history=self.history,
            judge_profile=self.judge_profile,
        )
        self.scheduler.bind(self._run_scheduled)
        # days_before=[] 等价于「不提醒」：不注册定时提醒 job，避免空跑产生误导；demo 下不注册自动提醒 job
        if (
            not config.app.demo_mode
            and config.schedule.enabled
            and config.reminder.enabled
            and self._reminder_tiers()
        ):
            self.scheduler.add_reminder_job(
                self._send_deadline_reminders, config.reminder.hour, config.reminder.minute
            )

    @staticmethod
    def _load_judge_profile(config: AppConfig):
        """judge.enabled 时加载企业资质画像：文件不存在返回 None（只列要求不判断），不合法启动即抛中文错误。

        ProfileError 不在这里吞掉——画像填错了还静默跑，用户会拿「待人工核实」当成「没这回事」。
        """
        if not config.judge.enabled:
            return None
        path = config.judge_profile_path()
        if not path.exists():
            return None
        from app.judge import load_profile

        return load_profile(path)

    @staticmethod
    def _build_parser(config: AppConfig) -> IntentParser:
        tz = config.schedule.timezone
        if config.intent.parser == "hybrid":
            llm = LlmIntentParser(config.intent.llm, tz=tz)
            if not llm.enabled():
                log.warning("intent.parser=hybrid 但未配置 LLM key（BIDAGENT_LLM_API_KEY 或 secrets.yaml intent.llm.api_key），当前等效 rule")
            # 无 key 时 HybridIntentParser 自身会退化为纯规则并改名 hybrid(no-llm)，health 可见
            return HybridIntentParser(llm=llm, tz=tz)
        if config.intent.parser == "llm":
            llm = LlmIntentParser(config.intent.llm, tz=tz)
            if llm.enabled():
                return llm
            log.warning("intent.parser=llm 但未配置 BIDAGENT_LLM_API_KEY，自动回退 rule")
        return RuleIntentParser(tz=tz)

    def _reminder_tiers(self) -> list[int]:
        """合法的提前天数档位（0..30，与 config.ReminderSection 校验一致），降序去重；0 代表 T-0 当天。"""
        tiers: set[int] = set()
        for raw in self.config.reminder.days_before or []:
            try:
                v = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 <= v <= 30:
                tiers.add(v)
        return sorted(tiers, reverse=True)

    def _reminder_pairs(self):
        return [("email", self.pusher), ("webhook", self.webhook)]

    def _due_items_for_channel(self, day, channel: str, rows: list | None = None) -> list[tuple[int, dict]]:
        """按 S7 规则筛出指定日期、指定通道应当发出的 (剩余天数, 行) 列表（只读，不发送不记账）。

        1. 档位日当天（days ∈ days_before）：尚未对该通道发过当日该天数提醒 → 入选；
        2. 漏档补发：昨天是配置档位 t=days+1（如 T-3）但该档位从未成功送达（停机错过），
           且今天尚未发过 → 补发一次，文案写真实剩余天数（「还有 2 天截止」）；
        3. 其余非档位日不发，避免新入库公告在中间日天天被提醒。
        """
        tiers = self._reminder_tiers()
        tier_set = set(tiers)
        if not tiers:
            return []
        if rows is None:
            rows = self.dedup.upcoming_deadlines(day, day + timedelta(days=max(tiers)))
        sent_date = day.isoformat()
        items: list[tuple[int, dict]] = []
        for r in rows:
            days = (r["deadline_date"] - day).days
            if days < 0:
                continue
            if days not in tier_set:
                prev_tier = days + 1
                if prev_tier not in tier_set:
                    continue
                if self.dedup.has_tier_delivered(r["fingerprint"], prev_tier):
                    continue
            if self.dedup.has_reminder(r["fingerprint"], days, sent_date, channel):
                continue
            items.append((days, r))
        items.sort(key=lambda x: (x[1]["deadline_date"], x[1]["title"]))
        return items

    def _send_deadline_reminders(self) -> None:
        """每天检查已见公告的投标截止日，按配置档位（默认 T-7/T-3/T-1/T-0）与漏档补发提醒。

        D4：先只读筛选，send_alert 成功后才逐条 record_reminder（写 days_left=实际剩余天数）；
        同天同通道用 has_reminder 幂等去重，重启不会重复轰炸同一天。
        """
        if self.config.app.demo_mode:
            log.info("演示模式：跳过后台自动截止提醒")
            return
        cfg = self.config.reminder
        if not cfg.enabled:
            return
        tiers = self._reminder_tiers()
        if not tiers:
            return
        today = today_in(self.config.schedule.timezone)
        try:
            rows = self.dedup.upcoming_deadlines(today, today + timedelta(days=max(tiers)))
        except Exception:
            log.exception("读取截止提醒数据失败")
            return
        # 每个推送入口各自去重：邮件失败不影响群机器人收到，重启也不会重复轰炸同一天
        for channel, pusher in self._reminder_pairs():
            if not getattr(pusher, "enabled", False):
                continue
            if getattr(pusher, "send_alert", None) is None:
                continue
            try:
                chosen = self._due_items_for_channel(today, channel, rows=rows)
            except Exception:
                log.exception("筛选截止提醒候选失败(channel=%s)", channel)
                continue
            if not chosen:
                continue
            text = "\n".join(_format_reminder_lines(chosen))
            try:
                _send_text_alert(pusher, "投标截止提醒", text, subject_prefix="")
            except Exception as exc:
                log.warning("截止提醒发送失败(%s，未记账，稍后可重试): %s", channel, exc)
                continue
            sent_date = today.isoformat()
            for days, r in chosen:
                try:
                    self.dedup.record_reminder(r["fingerprint"], days, sent_date, channel)
                except Exception:
                    log.exception("截止提醒发送成功后落账失败(%s, fp=%s)", channel, r["fingerprint"])

    def preview_deadline_reminders(self, target_date=None) -> dict:
        """S6 预览：只跑与真实发送完全相同的筛选函数，绝不发送、绝不写 deadline_reminder_log。

        target_date 不传默认今天（按各通道今天尚未发送过滤）；传明天日期可看「明早会推什么」。
        """
        from app.pipeline.fields import brief_fields

        day = target_date or today_in(self.config.schedule.timezone)
        tiers = self._reminder_tiers()
        rows = (
            self.dedup.upcoming_deadlines(day, day + timedelta(days=max(tiers))) if tiers else []
        )
        channels_out: list[dict] = []
        union: dict[str, dict] = {}
        for channel, pusher in self._reminder_pairs():
            enabled = bool(getattr(pusher, "enabled", False))
            chosen = self._due_items_for_channel(day, channel, rows=rows)
            label = "邮件" if channel == "email" else "群机器人"
            ch_items: list[dict] = []
            for days, r in chosen:
                brief = brief_fields(r.get("fields") or {})
                item = {
                    "fingerprint": r["fingerprint"],
                    "title": r["title"],
                    "url": r["url"],
                    "source": r["source"],
                    "deadline": r["deadline_date"].isoformat(),
                    "days_left": days,
                    "label": "今天截止" if days == 0 else f"还有 {days} 天截止",
                    "brief": brief,
                    "line": _format_reminder_item_line(days, r["title"]),
                }
                ch_items.append(item)
                if enabled:
                    if r["fingerprint"] not in union:
                        union[r["fingerprint"]] = {**item, "channels": []}
                    union[r["fingerprint"]]["channels"].append(channel)
            channels_out.append(
                {"key": channel, "label": label, "enabled": enabled, "count": len(ch_items), "items": ch_items}
            )
        ordered = sorted(union.values(), key=lambda x: (x["deadline"], x["title"]))
        return {
            "date": day.isoformat(),
            "is_today": day == today_in(self.config.schedule.timezone),
            "enabled": bool(self.config.reminder.enabled),
            "hour": int(self.config.reminder.hour),
            "minute": int(self.config.reminder.minute),
            "days_before": tiers,
            "channels": channels_out,
            "items": ordered,
            "count": len(ordered),
        }

    def test_deadline_reminders(self, target_date=None) -> dict:
        """S6 试发：向所有已启用通道发一条标明【测试】的提醒样例，绝不写 deadline_reminder_log。"""
        day = target_date or today_in(self.config.schedule.timezone)
        sent: list[str] = []
        errors: list[str] = []
        preview_count = 0
        for channel, pusher in self._reminder_pairs():
            if not getattr(pusher, "enabled", False):
                continue
            if getattr(pusher, "send_test_reminder", None) is None and getattr(pusher, "send_alert", None) is None:
                continue
            label = "邮件" if channel == "email" else "群机器人"
            chosen = self._due_items_for_channel(day, channel)
            if channel == "email":
                preview_count = len(chosen)
            else:
                preview_count = max(preview_count, len(chosen))
            body: list[str] = [
                "【测试】这是一条投标截止提醒格式测试，不消耗任何项目的正式提醒名额。",
                "",
            ]
            if chosen:
                body.extend(_format_reminder_lines(chosen[:5]))
                if len(chosen) > 5:
                    body.append(f"……（共 {len(chosen)} 条命中，此处仅展示前 5 条）")
            else:
                body.extend(
                    [
                        "所选日期暂无命中的正式提醒条目，以下展示文案格式示例：",
                        _format_reminder_item_line(0, "示例：某单位服务器采购项目"),
                        _format_reminder_item_line(3, "示例：某学院实验室设备采购项目"),
                    ]
                )
            body.extend(["", "—— 本消息为测试试发，未写入提醒账本，正式提醒仍按原规则正常发送。"])
            text = "\n".join(body)
            try:
                if callable(getattr(pusher, "send_test_reminder", None)):
                    target = pusher.send_test_reminder(text)
                else:
                    _send_text_alert(pusher, "【测试】投标截止提醒", text, subject_prefix="")
                    target = label
                sent.append(f"{label}→{target}")
            except Exception as exc:
                errors.append(f"{label}：{exc}")
        return {
            "sent": sent,
            "errors": errors,
            "date": day.isoformat(),
            "preview_count": preview_count,
        }

    def _run_scheduled(self, query: str, push_channels: str | None = None) -> None:
        """定时触发的入口：跑一轮但不再注册新任务（否则自己套自己）。"""
        if getattr(getattr(getattr(self, "config", None), "app", None), "demo_mode", False):
            log.info("演示模式：跳过后台定时订阅触发 query=%s", query)
            return
        try:
            if push_channels:
                self.pipeline.run(query, write_doc=True, allow_schedule=False, push_channels=push_channels)
            else:
                self.pipeline.run(query, write_doc=True, allow_schedule=False)
        except BusyException:
            # 「忙」不是故障：上一轮还没跑完，本轮让路。不打堆栈，免得日志里看着像出了事
            log.warning("定时任务跳过：上一轮仍在执行（query=%s）", query)
            # 但用户侧必须看得见「这轮没跑」，否则跳过与「今天没有公告」长得一样
            self.pipeline.record_event(query, "skipped", "上一轮仍在执行，本轮让路")
        except Exception as exc:
            log.exception("定时任务执行失败: %s", query)
            self.pipeline.record_event(query, "failed", f"{type(exc).__name__}: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    run_secrets_housekeeping(log)
    ctx = AppContext(config)
    app.state.ctx = ctx
    ctx.scheduler.start()
    restored = ctx.scheduler.restore()
    log.info(
        "启动完成 | mock=%s | 站点=%d | 指纹=%d | 解析器=%s | 邮件推送=%s（凭据来源：%s）| 群机器人=%s | 摘要=%s | 定时任务恢复=%d",
        config.crawler.mock,
        len(config.enabled_sites()),
        ctx.dedup.count(),
        ctx.parser.name,
        "就绪" if ctx.pusher.enabled else ("未配置" if config.push.email.enabled else "未启用"),
        credential_source(),
        "、".join(c.label for c in ctx.webhook.active) or "未配置",
        "就绪" if ctx.summarizer.enabled() else "未启用",
        restored,
    )
    yield
    ctx.scheduler.shutdown()


app = FastAPI(
    title="AI-Bid-Agent",
    description="招投标信息智能聚合 Agent —— 自然语言进，结构化 Word 出",
    version=__version__,
    lifespan=lifespan,
)
# 这里故意不挂 CORS：三种跑法全部同源——exe 由本进程直接托管 frontend/dist，
# 容器由 nginx 把 /api 反代到本进程，npm run dev 走 vite 的 server.proxy。
# 之前 allow_origins=["*"] 等于允许浏览器里打开的任意网页跨域调用本机接口
# （清指纹、删定时任务、触发全链路），而本服务没有鉴权。
app.include_router(router)


@app.exception_handler(BizException)
async def handle_biz(_: Request, exc: BizException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"success": False, "message": exc.message, "data": None},
    )


@app.exception_handler(Exception)
async def handle_unexpected(_: Request, exc: Exception) -> JSONResponse:
    log.exception("未预期异常", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"success": False, "message": f"服务内部错误：{type(exc).__name__}", "data": None},
    )


# ---- 前端静态托管：单进程同源形态（演示默认）。部署形态见 docs/前端与部署说明.md ----
_DIST = RESOURCE_ROOT / "frontend" / "dist"
if _DIST.exists():
    # API 路由在上面已注册，静态挂载兜底其余路径；html=True 让 / 直出 index.html
    app.mount("/", StaticFiles(directory=str(_DIST), html=True), name="frontend")
    log.info("前端已挂载: %s", _DIST)
else:
    log.warning("未找到前端构建产物 %s —— 仅提供 API；请先 cd frontend && npm install && npm run build", _DIST)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=load_config().app.port, reload=False)
