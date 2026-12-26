"""定时任务：APScheduler（BackgroundScheduler）+ SQLite 持久化。

设计：
  - 注册入口只有 add() 一个：内存注册（APScheduler）＋落盘（SqliteJobStore）一步完成
  - restore() 在进程启动后逐条重放落盘任务——这就是"重启不丢任务"的全部实现
  - 删除时内存与落盘同步删，两边永远一致

为什么不用 APScheduler 的 SQLAlchemyJobStore：见 store.py 模块注释。
"""

from __future__ import annotations

import hashlib
import inspect
import logging
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.common.tz import DEFAULT_TZ, now_in
from app.common.errors import BizException
from app.config import AppConfig
from app.schedule.store import SqliteJobStore

log = logging.getLogger(__name__)

# S9 订阅级推送通道模式：""＝跟随全局默认；"all"＝邮件+群；"email"＝仅邮件；"webhook"＝仅群；"none"＝只出文档不推送
PUSH_MODES = ("", "all", "email", "webhook", "none")

# 标准 cron 周日=0，APScheduler 用 mon..sun 名称，这里显式映射，避免歧义
_DOW = {"0": "sun", "1": "mon", "2": "tue", "3": "wed", "4": "thu", "5": "fri", "6": "sat", "7": "sun"}

# 系统内置任务（截止提醒）不进用户任务表，也不落 bid_job；用户接口看不到也删不掉
SYSTEM_PREFIX = "sys-"


class TaskScheduler:
    def __init__(self, config: AppConfig, store: SqliteJobStore | None = None) -> None:
        self._config = config
        self._store = store
        self._scheduler = BackgroundScheduler(timezone=config.schedule.timezone)
        self._job_func: Callable[..., None] | None = None
        # APScheduler 会把 kwargs 当参数传给任务函数，不能塞 cron；cron 与订阅通道模式只用于展示与触发，进程内记一份
        self._crons: dict[str, str] = {}
        self._push_modes: dict[str, str] = {}
        self._job_accepts_push_channels = False
        # 本次进程启动调度器的时刻：D7 只把「进程启动前就已计划触发」的项判为停机错过
        self._started_at: datetime | None = None

    def bind(self, job_func: Callable[..., None]) -> None:
        self._job_func = job_func
        try:
            params = inspect.signature(job_func).parameters.values()
            self._job_accepts_push_channels = any(
                p.name == "push_channels" or p.kind == inspect.Parameter.VAR_KEYWORD for p in params
            )
        except (TypeError, ValueError):
            self._job_accepts_push_channels = False

    def start(self) -> None:
        if not self._scheduler.running:
            self._scheduler.start()
            self._started_at = now_in(self._config.schedule.timezone)

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

    def add(self, query: str, cron: str, push_channels: str = "") -> str:
        if not self._config.schedule.enabled:
            raise BizException("定时功能已在配置中关闭（schedule.enabled=false）")
        if self._job_func is None:
            raise BizException("调度器尚未绑定执行器")
        if push_channels not in PUSH_MODES:
            raise BizException(f"push_channels 取值无效：{push_channels}（可选：空 / all / email / webhook / none）")

        job_id = "bid-" + hashlib.md5(f"{query}|{cron}".encode()).hexdigest()[:10]
        self._register(job_id, query, cron, push_channels=push_channels)
        if self._store is not None:
            self._store.save(job_id, query, cron, push_channels)
        return job_id

    def add_reminder_job(self, func: Callable[[], None], hour: int = 8, minute: int = 30) -> str:
        """每天固定时刻跑一次的系统任务（投标截止提醒）。不落库、不出现在用户任务列表。"""
        job_id = SYSTEM_PREFIX + "deadline-reminder"
        self._scheduler.add_job(
            func,
            trigger=CronTrigger(hour=hour, minute=minute, timezone=self._config.schedule.timezone),
            id=job_id,
            name="投标截止提醒",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=300,
        )
        return job_id

    def restore(self) -> int:
        """进程启动后重放落盘任务。返回恢复条数；单条失败只记日志，不拖垮其余。"""
        if not self._config.schedule.enabled or self._store is None or self._job_func is None:
            return 0
        restored = 0
        paused = self._store.paused_ids()
        if hasattr(self._store, "rows"):
            raw_rows = self._store.rows()
            triples = [(r["job_id"], r["query"], r["cron"], r.get("push_channels") or "") for r in raw_rows]
        else:
            triples = [(job_id, query, cron, "") for job_id, query, cron in self._store.all()]
        for job_id, query, cron, mode in triples:
            try:
                self._register(job_id, query, cron, push_channels=mode)
                if job_id in paused:
                    self._scheduler.pause_job(job_id)
                restored += 1
            except Exception:
                log.exception("定时任务恢复失败 job=%s query=%s", job_id, query)
        return restored

    def list_jobs(self) -> list[dict]:
        out = []
        for job in self._scheduler.get_jobs():
            if job.id.startswith(SYSTEM_PREFIX):
                continue
            paused = job.next_run_time is None
            out.append(
                {
                    "id": job.id,
                    "query": job.args[0] if job.args else "",
                    "cron": self._crons.get(job.id, ""),
                    "push_channels": self._push_modes.get(job.id, ""),
                    "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                    "paused": paused,
                }
            )
        return out

    def missed_jobs(self, history, now: datetime | None = None) -> dict[str, str]:
        """D7：返回「疑似因停机错过计划执行」的任务 → 上次计划触发时刻 ISO 串（job_id → iso）。

        判定边界（五条全满足才报，宁可少报也不误报）：
          1. 任务未暂停（系统任务不在列表内）；
          2. 上次计划触发点在过去 24 小时窗口内；
          3. 距现在已超过 5 分钟（misfire_grace_time 宽限期内的任务交给 APScheduler 自己补跑，
             也避开「09:00 计划、09:00:20 正在跑、run_history 还没落」的假错过）；
          4. 计划触发点早于本进程调度器启动时刻（本次进程已在运行时的计划不属于停机错过），
             且晚于任务首次入库时刻（15 点新建每天 9 点任务，不能冤枉 9 点没跑）；
          5. `run_history` 里该查询在该计划时刻之后没有任何记录（失败/跳过也会留痕，均不算漏掉；
             用户事后点过同查询「立即执行」也会落 `run_history`，徽标随之自动消失）。
        已知边界：进程未重启的睡眠唤醒不挂停机徽标；超过 24 小时才开机补看的周任务不在窗口内。
        """
        if not self._config.schedule.enabled or history is None or not hasattr(history, "has_run_since"):
            return {}
        tz = self._config.schedule.timezone
        current = now or now_in(tz)
        started_at = self._started_at or current
        created_map = self._store.created_map() if self._store is not None else {}
        out: dict[str, str] = {}
        for job in self.list_jobs():
            if job["paused"] or not job["cron"]:
                continue
            job_id = job["id"]
            try:
                trigger = to_trigger(job["cron"], tz)
            except Exception:
                continue
            prev = _prev_fire_within(trigger, current, hours=24)
            if prev is None:
                continue
            if (current - prev).total_seconds() <= 300:
                continue
            if prev >= started_at:
                continue
            created_raw = created_map.get(job_id) or ""
            if created_raw:
                try:
                    created_dt = datetime.fromisoformat(created_raw)
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=ZoneInfo(tz))
                    if prev <= created_dt:
                        continue
                except ValueError:
                    pass
            try:
                ran = history.has_run_since(job["query"], prev.isoformat())
            except Exception:
                log.exception("查询停机错过历史记录失败 job=%s", job_id)
                continue
            if not ran:
                out[job_id] = prev.isoformat()
        return out

    def pause(self, job_id: str) -> bool:
        if self._scheduler.get_job(job_id) is None:
            return False
        self._scheduler.pause_job(job_id)
        if self._store is not None:
            self._store.set_paused(job_id, True)
        return True

    def resume(self, job_id: str) -> bool:
        if self._scheduler.get_job(job_id) is None:
            return False
        self._scheduler.resume_job(job_id)
        if self._store is not None:
            self._store.set_paused(job_id, False)
        return True

    def update(
        self,
        job_id: str,
        query: str | None = None,
        cron: str | None = None,
        push_channels: str | None = None,
    ) -> dict | None:
        """S8/S9 修改订阅的频率、查询原话或推送通道。

        - 不触发抓取，也不改 job_id（前端引用与库主键保持稳定）；
        - 先校验全部入参再写内存/落盘，非法 cron 或通道不落库；
        - 保留原 paused 状态（replace_existing 会把暂停任务重新算 next_run_time，需显式恢复暂停）。
        """
        cur = self.get_job(job_id)
        if cur is None:
            return None
        new_query = cur["query"] if query is None else str(query).strip()
        if len(new_query) < 2:
            raise BizException("查询原话不能为空（至少 2 个字）", status_code=400)
        new_cron = cur["cron"] if cron is None else str(cron).strip()
        to_trigger(new_cron, self._config.schedule.timezone)  # 非法 cron 在这里抛 BizException
        new_mode = cur.get("push_channels") or "" if push_channels is None else str(push_channels).strip()
        if new_mode not in PUSH_MODES:
            raise BizException(
                "push_channels 取值无效（可选：空（跟随全局）/ all / email / webhook / none）",
                status_code=400,
            )
        was_paused = bool(cur["paused"])
        self._register(job_id, new_query, new_cron, push_channels=new_mode)
        if was_paused:
            self._scheduler.pause_job(job_id)
        if self._store is not None:
            self._store.update(job_id, new_query, new_cron, new_mode)
            if was_paused:
                self._store.set_paused(job_id, True)
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict | None:
        if job_id.startswith(SYSTEM_PREFIX):
            return None
        for j in self.list_jobs():
            if j["id"] == job_id:
                return j
        return None

    def remove(self, job_id: str) -> bool:
        if job_id.startswith(SYSTEM_PREFIX):
            return False
        in_memory = self._scheduler.get_job(job_id) is not None
        if in_memory:
            self._scheduler.remove_job(job_id)
        self._crons.pop(job_id, None)
        self._push_modes.pop(job_id, None)
        in_store = self._store.delete(job_id) if self._store is not None else False
        return in_memory or in_store

    @staticmethod
    def now(tz: str = DEFAULT_TZ) -> str:
        return now_in(tz).isoformat(timespec="seconds")

    # ------------------------------------------------------ 内部

    def _register(self, job_id: str, query: str, cron: str, push_channels: str = "") -> None:
        trigger = to_trigger(cron, self._config.schedule.timezone)
        kwargs = (
            {"push_channels": push_channels}
            if push_channels and self._job_accepts_push_channels
            else {}
        )
        self._scheduler.add_job(
            self._job_func,
            trigger=trigger,
            args=[query],
            kwargs=kwargs,
            id=job_id,
            name=query,
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=300,
        )
        self._crons[job_id] = cron
        self._push_modes[job_id] = push_channels


def _prev_fire_within(trigger: CronTrigger, now: datetime, hours: int = 24) -> datetime | None:
    """回推 `[now - hours, now)` 内最近一次 cron 触发时刻。

    直接用 APScheduler `CronTrigger.get_next_fire_time` 逐跳推进（按字段跳值而非逐分钟扫），
    不需要引入 croniter 依赖，也能完整保留周几映射、跨月等语义。
    """
    cursor = now - timedelta(hours=hours)
    last: datetime | None = None
    for _ in range(1500):
        nxt = trigger.get_next_fire_time(cursor, cursor)
        if nxt is None or nxt >= now:
            break
        last = nxt
        cursor = nxt
    return last


def to_trigger(cron: str, timezone: str) -> CronTrigger:
    fields = cron.split()
    if len(fields) != 5:
        raise BizException(f"cron 必须是五段（分 时 日 月 周），收到：{cron}")
    minute, hour, day, month, dow = fields
    if dow not in ("*", "?"):
        dow = _DOW.get(dow, dow)
    try:
        return CronTrigger(
            minute=minute, hour=hour, day=day, month=month, day_of_week=dow, timezone=timezone
        )
    except ValueError as exc:
        raise BizException(f"cron 表达式非法（{cron}）：{exc}", status_code=400) from exc
