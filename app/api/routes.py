"""REST 层：薄，不写业务。每个端点 <= 5 行，业务都在 service 里。"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import __version__ as APP_VERSION
from app.common.errors import BizException
from app.push.emailer import EmailPushError
from app.push.webhook import WebhookPushError

router = APIRouter(prefix="/api", tags=["bid-agent"])


class IntentRequest(BaseModel):
    query: str = Field(..., min_length=2, description="用户原话，如：最近3个月的合肥充电桩招标信息")


class RunRequest(BaseModel):
    query: str = Field(..., min_length=2)
    write_doc: bool = Field(True, description="是否生成 Word")
    schedule: bool = Field(True, description="原话带频率时是否注册定时任务")


def _ctx(request: Request):
    return request.app.state.ctx


# 比对的是路径末段名（下面的 bare），所以这里必须写末段：Windows 的 `\\.\nul` → nul，
# Linux 的 /dev/null → null。早先写成全路径 "/dev/null"，在 Linux 上永远匹配不上——
# Windows 本地全绿、CI 直接红（2026-12-05 实际踩到）。
_NULL_DEVICES = {"nul", "null"}


def _log_file() -> str | None:
    """反查根 logger 上的文件 handler：exe 默认落盘；源码/Docker 开 BIDAGENT_FILE_LOG=1 时落盘，否则为 None。

    放进 health 是为了让人知道「日志在哪」，而不是遇到问题再去猜。
    跳过指向空设备的 handler——pytest 之类的测试框架会挂一个，那不是给人看的日志。
    """
    for handler in logging.getLogger().handlers:
        name = getattr(handler, "baseFilename", None)
        if not name:
            continue
        bare = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if bare in _NULL_DEVICES:
            continue
        return str(name)
    return None


def _browser_status() -> dict:
    """health 里的浏览器自证：探测失败也不能拖垮 health。"""
    try:
        from app.crawler.playwright_client import browser_status

        return browser_status()
    except Exception as exc:  # 探测本身不应中断健康检查
        return {"available": False, "reason": type(exc).__name__}


def _forbid_demo(request: Request, action: str) -> None:
    """演示模式守卫：看得见数据，点不出副作用。"""
    if _ctx(request).config.app.demo_mode:
        raise BizException(f"演示模式已开启，「{action}」已禁用（config.yaml 的 app.demo_mode）", status_code=403)


# ---------------------------------------------------------------- 基础

@router.get("/health")
def health(request: Request) -> dict:
    ctx = _ctx(request)
    cfg = ctx.config
    data = {
        "status": "ok",
        "version": APP_VERSION,
        "mock": cfg.crawler.mock,
        "demo_mode": cfg.app.demo_mode,
        "parser": ctx.parser.name,
        "sites": [
            {
                "code": s.code,
                "name": s.name,
                "enabled": s.enabled,
                "needs_login": s.needs_login,
                "placeholder": s.placeholder,
            }
            for s in cfg.crawler.sites
        ],
        "fingerprints": ctx.dedup.count(),
        "scheduled_jobs": len(ctx.scheduler.list_jobs()),
        "output_dir": str(cfg.output_path()),
        # 指纹库所在目录：本机若同时跑着容器(:80)与本地/exe(:8000)，两套各有一份指纹库，
        # 这个字段用来一眼确认当前看的是哪一套（两边定时任务都开着时会各跑各的）
        "data_dir": str(cfg.db_path().parent),
        "push": ctx.pusher.status(),
        "push_webhook": ctx.webhook.status(),
        "browsers": _browser_status(),
        "log_file": _log_file(),
        "summary": {"enabled": ctx.summarizer.enabled(), "model": ctx.summarizer.model if ctx.summarizer.enabled() else None},
        "reminder": {
            "enabled": cfg.reminder.enabled,
            "hour": cfg.reminder.hour,
            "minute": cfg.reminder.minute,
            "days_before": cfg.reminder.days_before,
        },
        "run_history": ctx.history.count(),
        # 最近一轮到底跑成什么样：失败、跳过与「今天没有公告」必须能分开看
        "last_run": ctx.history.latest(),
        "consecutive_failures": ctx.history.consecutive_failures(),
    }
    # 统一信封：前端解包逻辑要求 {success, data}，裸dict会被前端判为失败
    try:
        data["pending_delivery"] = ctx.pipeline.pending_delivery_summary()
    except Exception:
        data["pending_delivery"] = {"items": 0, "by_channel": {}, "hours": 72}
    return {"success": True, "data": data}


@router.post("/intent/parse")
def parse_intent(req: IntentRequest, request: Request) -> dict:
    """只解析、不抓取。调规则/提示词时最常用的调试口。"""
    ctx = _ctx(request)
    intent = ctx.pipeline.parse_only(req.query)
    return {"success": True, "data": intent.to_dict()}


# ---------------------------------------------------------------- 主流程

@router.post("/pipeline/run")
def run_pipeline(req: RunRequest, request: Request) -> dict:
    """一句话跑完整条链路：解析 -> 抓取 -> 清洗 -> 去重 -> 出 Word -> 挂定时。

    上一轮还在执行时返回 409（锁在 PipelineService.run 里，定时入口同样受它约束）。
    """
    ctx = _ctx(request)
    demo = ctx.config.app.demo_mode
    allow_schedule = req.schedule and not demo
    result = ctx.pipeline.run(req.query, write_doc=req.write_doc, allow_schedule=allow_schedule)
    if demo and req.schedule and not result.scheduled_job:
        # 只读模式下的预期行为，不是故障：中性提示
        result.notes.append("演示模式：定时注册已跳过（写操作禁用）")
    return {"success": True, "data": result.to_dict()}


@router.get("/pipeline/progress")
def pipeline_progress(request: Request) -> dict:
    """E1：流程轨道真实进度（进程内只读快照，不碰库、不抢执行锁；前端仅在运行期间轮询）。"""
    ctx = _ctx(request)
    return {"success": True, "data": ctx.pipeline.progress()}


@router.post("/fingerprints/clear")
def clear_fingerprints(request: Request) -> dict:
    """清空去重库。演示“首次全量 / 二次增量”时用。"""
    _forbid_demo(request, "清空指纹库")
    ctx = _ctx(request)
    removed = ctx.dedup.clear()
    return {"success": True, "message": f"已清空 {removed} 条指纹", "data": {"removed": removed}}


@router.post("/fingerprints/retry")
def retry_fingerprints(request: Request) -> dict:
    """手动补推近 72 小时内 Word 生成失败或未送达的条目（不清指纹，每个通道只补未送达部分）。"""
    _forbid_demo(request, "补推未送达")
    ctx = _ctx(request)
    data = ctx.pipeline.retry_undelivered()
    return {"success": True, "message": data["message"], "data": data}


# ---------------------------------------------------------------- 历史趋势

@router.get("/history/daily")
def history_daily(request: Request, days: int = 14) -> dict:
    """按日聚合的运行/新增统计（缺数日期补零），前端画趋势图。"""
    ctx = _ctx(request)
    return {"success": True, "data": ctx.history.daily(days=days)}


@router.get("/history/recent")
def history_recent(
    request: Request,
    limit: int = 20,
    offset: int = 0,
    q: str | None = None,
    status: str | None = None,
) -> dict:
    """最近几轮流水线的原始记录（含是否有可回看的结果快照）。

    S10：支持按原话/关键词/区域搜索、按状态过滤、翻页，并回总条数。
    """
    ctx = _ctx(request)
    return {
        "success": True,
        "data": ctx.history.recent(limit=limit, offset=offset, q=q, status=status),
    }


@router.get("/history/recent/{run_id}")
def history_result(run_id: int, request: Request) -> dict:
    """取回某一轮运行的完整结果快照，供页面重新渲染结果卡。

    D6：顺手回一个 doc_exists——原始 Word 可能被清理或换了机器，
    前端据此把下载入口置灰并给「重新导出」，别让人点了才发现 404。
    """
    ctx = _ctx(request)
    snapshot = ctx.history.get_result(run_id)
    if snapshot is None:
        raise BizException(f"第 {run_id} 轮没有可回看的结果快照（可能已超过保留上限）", status_code=404)
    snapshot["doc_exists"] = _doc_exists(ctx, snapshot.get("doc_path"))
    return {"success": True, "data": snapshot}


@router.post("/history/recent/{run_id}/export")
def history_export(run_id: int, request: Request) -> dict:
    """S10：照着历史快照重新导出一份 Word（不抓站、不改指纹、不推送）。"""
    _forbid_demo(request, "历史补导出 Word")
    ctx = _ctx(request)
    snapshot = ctx.history.get_result(run_id)
    if snapshot is None:
        raise BizException(f"第 {run_id} 轮没有可回看的结果快照（可能已超过保留上限）", status_code=404)
    doc_path = ctx.pipeline.regenerate_from_snapshot(snapshot)
    return {"success": True, "message": "已按快照重新导出 Word", "data": {"doc_path": doc_path}}


def _doc_exists(ctx, doc_path: str | None) -> bool:
    """快照记录的 Word 是否还在产物目录里。只认文件名，路径穿越与自定义输出目录都能对上。"""
    if not doc_path:
        return False
    try:
        return (ctx.config.output_path() / Path(doc_path).name).exists()
    except OSError:
        return False


# ---------------------------------------------------------------- 推送

@router.post("/push/test")
def test_push(request: Request) -> dict:
    """给所有已启用渠道各发一条连通性测试（邮件 + 飞书/钉钉群），不用等真实抓取。"""
    _forbid_demo(request, "推送自测")
    ctx = _ctx(request)
    sent: list[str] = []
    errors: list[str] = []
    if ctx.pusher.enabled:
        try:
            sent.append(f"邮件→{ctx.pusher.send_test()}")
        except EmailPushError as exc:
            errors.append(str(exc))
    if ctx.webhook.enabled:
        try:
            sent.append(f"群机器人→{ctx.webhook.send_test()}")
        except WebhookPushError as exc:
            errors.append(str(exc))
    if not sent and not errors:
        raise BizException("没有任何已启用的推送渠道：先在 config/secrets.yaml 填邮件凭据或 webhook 地址")
    if errors and not sent:
        raise BizException("；".join(errors))
    return {
        "success": True,
        "message": "已发送：" + "、".join(sent) + ("；失败：" + "；".join(errors) if errors else ""),
        "data": {"sent": sent, "errors": errors},
    }


# ---------------------------------------------------------------- 截止提醒预览与试发（S6）


@router.get("/reminders/preview")
def preview_reminders(request: Request, date: str | None = None) -> dict:
    """只读预览截止提醒会筛出哪些条目（绝不发送、绝不写提醒账本）。

    date 可选（YYYY-MM-DD），默认今天；传明天日期可查看「明早会推什么」。
    """
    from datetime import date as _date

    day = None
    if date:
        try:
            day = _date.fromisoformat(date.strip())
        except ValueError as exc:
            raise BizException("date 参数须为 YYYY-MM-DD 格式的日期", status_code=400) from exc
    ctx = _ctx(request)
    return {"success": True, "data": ctx.preview_deadline_reminders(day)}


@router.post("/reminders/test")
def test_reminder(request: Request) -> dict:
    """给已启用推送通道发一条标明【测试】的提醒样例；不消耗任何项目的正式提醒名额。"""
    _forbid_demo(request, "截止提醒测试")
    ctx = _ctx(request)
    res = ctx.test_deadline_reminders()
    if not res["sent"] and not res["errors"]:
        raise BizException("没有任何已启用的推送渠道：先在 config/secrets.yaml 填邮件凭据或 webhook 地址")
    if res["errors"] and not res["sent"]:
        raise BizException("；".join(res["errors"]))
    msg = "已发送测试提醒（未消耗正式提醒名额）：" + "、".join(res["sent"])
    if res["errors"]:
        msg += "；失败：" + "；".join(res["errors"])
    return {"success": True, "message": msg, "data": res}


# ---------------------------------------------------------------- 定时任务

@router.get("/tasks")
def list_tasks(request: Request) -> dict:
    ctx = _ctx(request)
    jobs = ctx.scheduler.list_jobs()
    missed_fn = getattr(ctx.scheduler, "missed_jobs", None)
    missed = missed_fn(ctx.history) if callable(missed_fn) else {}
    for job in jobs:
        job["last_run"] = ctx.history.latest_for_query(job["query"])
        job["missed_scheduled_at"] = missed.get(job["id"])
    return {"success": True, "data": jobs}


@router.post("/tasks/{job_id}/pause")
def pause_task(job_id: str, request: Request) -> dict:
    _forbid_demo(request, "暂停定时任务")
    ctx = _ctx(request)
    if not ctx.scheduler.pause(job_id):
        raise BizException(f"任务不存在：{job_id}", status_code=404)
    return {"success": True, "message": "已暂停", "data": ctx.scheduler.get_job(job_id)}


@router.post("/tasks/{job_id}/resume")
def resume_task(job_id: str, request: Request) -> dict:
    _forbid_demo(request, "恢复定时任务")
    ctx = _ctx(request)
    if not ctx.scheduler.resume(job_id):
        raise BizException(f"任务不存在：{job_id}", status_code=404)
    return {"success": True, "message": "已恢复", "data": ctx.scheduler.get_job(job_id)}


class TaskUpdateRequest(BaseModel):
    query: str | None = Field(None, description="查询原话（不传则不改）")
    cron: str | None = Field(None, description="五段 cron（不传则不改）")
    push_channels: str | None = Field(None, description="推送通道：空/all/email/webhook/none（不传则不改）")


@router.patch("/tasks/{job_id}")
def update_task(job_id: str, body: TaskUpdateRequest, request: Request) -> dict:
    """S8/S9 修改订阅频率、原话或通道：不触发抓取，保留暂停态与任务 ID。"""
    _forbid_demo(request, "修改定时任务")
    if body.query is None and body.cron is None and body.push_channels is None:
        raise BizException("请至少提供要修改的字段（query、cron 或 push_channels）", status_code=400)
    ctx = _ctx(request)
    updated = ctx.scheduler.update(
        job_id, query=body.query, cron=body.cron, push_channels=body.push_channels
    )
    if updated is None:
        raise BizException(f"任务不存在：{job_id}", status_code=404)
    history = getattr(ctx, "history", None)
    if history is not None:
        updated["last_run"] = history.latest_for_query(updated["query"])
    missed_fn = getattr(ctx.scheduler, "missed_jobs", None)
    updated["missed_scheduled_at"] = missed_fn(history).get(job_id) if callable(missed_fn) and history is not None else None
    return {"success": True, "message": "已更新订阅设置（未触发抓取）", "data": updated}


@router.post("/tasks/{job_id}/run")
def run_task_now(job_id: str, request: Request) -> dict:
    """立即执行某个订阅：与定时触发同语义（不重新注册任务，沿用订阅通道选择），受并发锁约束。"""
    _forbid_demo(request, "立即执行定时任务")
    ctx = _ctx(request)
    job = ctx.scheduler.get_job(job_id)
    if job is None:
        raise BizException(f"任务不存在：{job_id}", status_code=404)
    mode = job.get("push_channels") or ""
    if mode:
        result = ctx.pipeline.run(job["query"], write_doc=True, allow_schedule=False, push_channels=mode)
    else:
        result = ctx.pipeline.run(job["query"], write_doc=True, allow_schedule=False)
    return {"success": True, "data": result.to_dict()}


@router.delete("/tasks/{job_id}")
def delete_task(job_id: str, request: Request) -> dict:
    _forbid_demo(request, "删除定时任务")
    ctx = _ctx(request)
    if not ctx.scheduler.remove(job_id):
        raise BizException(f"任务不存在：{job_id}", status_code=404)
    return {"success": True, "message": "已删除", "data": {"id": job_id}}


# ---------------------------------------------------------------- 产物

@router.get("/files")
def list_files(request: Request) -> dict:
    ctx = _ctx(request)
    out = ctx.config.output_path()
    if not out.exists():
        return {"success": True, "data": []}
    files = [
        {
            "name": p.name,
            "size": p.stat().st_size,
            "modified": p.stat().st_mtime,
            "url": f"/api/files/{p.name}",
        }
        for p in sorted(out.glob("*.docx"), key=lambda x: x.stat().st_mtime, reverse=True)
    ]
    return {"success": True, "data": files}


@router.get("/files/{name}")
def download_file(name: str, request: Request) -> FileResponse:
    ctx = _ctx(request)
    target = _resolve_inside(ctx.config.output_path(), name)
    if not target.exists():
        raise BizException(f"文件不存在：{name}", status_code=404)
    return FileResponse(str(target), filename=target.name)


def _resolve_inside(base: Path, name: str) -> Path:
    """只允许取 base 目录下的文件名，挡掉 ../ 路径穿越。"""
    if Path(name).name != name:
        raise BizException("非法文件名", status_code=400)
    target = (base / name).resolve()
    if base.resolve() not in target.parents:
        raise BizException("非法路径", status_code=400)
    return target
