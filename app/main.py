"""应用装配：所有组件在这里组装一次，路由只取不建。

依赖注入用的是“显式构造”而不是一堆 @Bean / Depends：
项目就六七个组件，一眼能看出谁依赖谁，比框架魔法更好维护。
"""

from __future__ import annotations

import logging
import sys
from contextlib import asynccontextmanager
from datetime import timedelta
from logging.handlers import RotatingFileHandler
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


def _setup_file_logging() -> Path | None:
    """exe 形态没有控制台（PyInstaller 下 stderr 不可见），日志等于丢进虚空。

    落一份到 exe 旁 data/app.log：用户遇到「抓不到 / 推不出去」时能自己翻，
    也省去让对方截图复现。只对打包形态启用——源码运行有终端，落盘只会给开发和测试添垃圾。
    目录不可写时静默放弃，日志不该把主流程拖死。
    """
    if not getattr(sys, "frozen", False):
        return None
    try:
        log_dir = BASE_DIR / "data"
        log_dir.mkdir(parents=True, exist_ok=True)
        target = log_dir / "app.log"
        # 幂等：重复调用不该挂第二个 handler，否则每条日志都写两遍
        if any(getattr(h, "baseFilename", None) == str(target) for h in logging.getLogger().handlers):
            return target
        handler = RotatingFileHandler(target, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s"))
        logging.getLogger().addHandler(handler)
        return target
    except Exception:  # 只读目录、权限不足
        return None


LOG_FILE = _setup_file_logging()
log = logging.getLogger("bidagent")


class AppContext:
    """运行时容器：一个实例串起全部模块。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.parser: IntentParser = self._build_parser(config)
        self.crawler = build_crawler(config)
        self.cleaner = RuleCleaner(config)
        self.dedup = SqliteFingerprintStore(config.db_path(), tz=config.schedule.timezone)
        self.jobstore = SqliteJobStore(config.db_path(), tz=config.schedule.timezone)
        self.docgen = WordDocGenerator(config)
        self.scheduler = TaskScheduler(config, self.jobstore)
        self.pusher = EmailPusher(config)
        self.webhook = WebhookPusher(config)
        self.summarizer = NoticeSummarizer(config)
        self.history = SqliteRunHistory(config.db_path())
        self.pipeline = PipelineService(
            config=config,
            parser=self.parser,
            crawler=self.crawler,
            cleaner=self.cleaner,
            dedup=self.dedup,
            docgen=self.docgen,
            scheduler=self.scheduler,
            pusher=self.pusher,
            pushers=[self.webhook],
            summarizer=self.summarizer,
            history=self.history,
        )
        self.scheduler.bind(self._run_scheduled)
        if config.schedule.enabled and config.reminder.enabled:
            self.scheduler.add_reminder_job(
                self._send_deadline_reminders, config.reminder.hour, config.reminder.minute
            )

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

    def _send_deadline_reminders(self) -> None:
        """每天检查已见公告的投标截止日，按 T-7/T-3/T-1 提醒一次（同天同通道去重）。"""
        cfg = self.config.reminder
        if not cfg.enabled:
            return
        today = today_in(self.config.schedule.timezone)
        wanted = set(cfg.days_before)
        if not wanted:
            return
        try:
            rows = self.dedup.upcoming_deadlines(today, today + timedelta(days=max(wanted)))
        except Exception:
            log.exception("读取截止提醒数据失败")
            return
        items = []
        for r in rows:
            days = (r["deadline_date"] - today).days
            if days in wanted:
                items.append((days, r))
        if not items:
            return
        # 每个推送入口各自去重：邮件失败不影响群机器人收到，重启也不会重复轰炸同一天
        for pusher, channel in ((self.pusher, "email"), (self.webhook, "webhook")):
            if not getattr(pusher, "enabled", False):
                continue
            send_alert = getattr(pusher, "send_alert", None)
            if send_alert is None:
                continue
            # D4：先只读查重，不提前占坑——发送成功后再记账，失败当天后续触发仍可重试。
            # 并发防重由系统提醒任务 max_instances=1 + coalesce=True 保证（不会同刻跑两趟提醒）。
            chosen = [
                (days, r)
                for days, r in items
                if not self.dedup.has_reminder(r["fingerprint"], days, today.isoformat(), channel)
            ]
            if not chosen:
                continue
            chosen.sort(key=lambda x: (x[1]["deadline_date"], x[1]["title"]))
            lines = ["以下公告即将到投标截止时间，请留意："]
            for days, r in chosen:
                fields = r["fields"]
                lines.append(f"· 还有 {days} 天截止：{r['title']}")
                brief = brief_fields(fields)
                if brief:
                    lines.append(f"  {brief}")
                lines.append(f"  来源：{r['source'] or '—'}")
                lines.append(f"  链接：{r['url']}")
            try:
                send_alert("投标截止提醒", "\n".join(lines))
            except Exception as exc:
                log.warning("截止提醒发送失败(%s，未记账，稍后可重试): %s", channel, exc)
                continue
            sent_date = today.isoformat()
            for days, r in chosen:
                try:
                    self.dedup.record_reminder(r["fingerprint"], days, sent_date, channel)
                except Exception:
                    log.exception("截止提醒发送成功后落账失败(%s, fp=%s)", channel, r["fingerprint"])

    def _run_scheduled(self, query: str) -> None:
        """定时触发的入口：跑一轮但不再注册新任务（否则自己套自己）。"""
        try:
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
