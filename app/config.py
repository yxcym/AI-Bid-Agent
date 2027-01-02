"""配置加载：config/config.yaml -> 强类型对象。

用 pydantic 校验而不是裸 dict，是为了配错一个字段就在启动时报错，
而不是跑到一半 NPE。
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# 问句里没写时间时默认回溯多少天。规则解析器、LLM 解析器、抓取模板三处必须一致——
# 否则同一句「充电桩招标信息」会因为走了哪条解析路径而拿到不同宽度的时间窗。
DEFAULT_WINDOW_DAYS = 90

# ---- 冻结环境（PyInstaller 单文件 exe）路径分流 ----
# 只读资源（内嵌的 frontend/dist、配置模板）解包在 _MEIPASS；可写数据（data/、output/、
# 用户可编辑的 config/config.yaml、config/secrets.yaml）落 exe 旁——否则写到临时目录，
# 程序一退出就蒸发。
import sys

import shutil

_FROZEN = getattr(sys, "frozen", False)
if _FROZEN:
    RESOURCE_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    BASE_DIR = Path(sys.executable).resolve().parent
    CONFIG_PATH = BASE_DIR / "config" / "config.yaml"
else:
    RESOURCE_ROOT = PROJECT_ROOT
    BASE_DIR = PROJECT_ROOT
    CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"


def ensure_user_config() -> str:
    """冻结模式首次运行：把内嵌模板复制到 exe 旁（用户可编辑、可持久化）。"""
    if not _FROZEN:
        return ""
    msgs: list[str] = []
    cfg_dir = BASE_DIR / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    target = cfg_dir / "config.yaml"
    if not target.exists():
        # 优先用随包附带的「评委版预设」（config.offline.yaml）：演示沙箱 + 三条推送通道全关 +
        # 单文件 exe 拿不到 Chromium 的站点先停用。这样 exe 单独拷走、双击即跑，不用先配凭据。
        offline = RESOURCE_ROOT / "config" / "config.offline.yaml"
        if offline.exists():
            shutil.copyfile(offline, target)
            msgs.append(f"已生成默认配置 {target}（评委版预设：演示模式、不推送）")
        else:
            shutil.copyfile(RESOURCE_ROOT / "config" / "config.yaml", target)
            msgs.append(f"已生成默认配置 {target}")
    example = cfg_dir / "secrets.yaml.example"
    if not example.exists():
        shutil.copyfile(RESOURCE_ROOT / "config" / "secrets.yaml.example", example)
    lex_target = cfg_dir / "intent_lexicon.yaml"
    lex_src = RESOURCE_ROOT / "config" / "intent_lexicon.yaml"
    if lex_src.exists() and not lex_target.exists():
        shutil.copyfile(lex_src, lex_target)
    if msgs:
        print(*msgs, sep="\n")
    return "; ".join(msgs)


class SiteConfig(BaseModel):
    """一个招标信息站点的抓取参数。"""

    code: str
    name: str
    base_url: str
    # 站点地域归属："合肥" 表示地域专属站（只覆盖该地域，输入其他地域时优先匹配地域专属站）；
    # "全国" 或留空表示不区分地域的站点。仅用于地域一致性校验，不改变指纹与结果展示口径。
    region: str = ""
    # 列表页模板，支持 {keyword} {page} {start_date} {end_date} 占位
    list_url: str
    needs_login: bool = False
    # S2：占位站——配了但没接通的示例站点（如 demo_login）。
    # 它与「默认停用」（ggzy 之类暂停用的真实站点）不是一回事，
    # health 里单列出来，前端才不会把占位当成「我们覆盖了但你没开」。
    placeholder: bool = False
    # 渲染引擎：http = httpx 直连（快）；playwright = 无头 Chromium（过 WAF / JS 渲染站点）
    # playwright 仅支持 html 形态；exe 体积里不带浏览器，缺浏览器时降级为 notes（中性提示）
    engine: str = "http"
    # 详情页正文容器的 CSS 选择器；留空则走通用抽取（常见命名 → 文本密度 → body 兜底）
    detail_selector: str = ""
    # 可选的公告概要区选择器：只把「预算/采购人」等元数据追加到正文末尾供字段抽取，
    # 不占用 Word 展示的正文前段（例：ccgp 的 div.vF_detail_main 含公告概要表）
    detail_meta_selector: str = ""
    # 响应形态：html = 服务端直出网页（bs4 选择器）；json = AJAX 接口（字段映射）
    data_format: str = "html"
    # ---- html 模式 ----
    item_selector: str = "li"
    title_selector: str = "a"
    link_selector: str = "a"
    date_selector: str = ""
    content_selector: str = ""
    # ---- json 模式 ----
    # 条目数组的取值路径，点号分隔；路径中若遇 JSON 字符串会自动再解一层
    json_items_path: str = ""
    json_title_field: str = "title"
    json_date_field: str = ""
    # 直链字段；没有直链时用 json_url_template 按 {字段} / {字段.compact} 构造
    json_url_field: str = ""
    json_url_template: str = ""
    json_content_fields: list[str] = Field(default_factory=list)
    # 额外请求头（Referer 等），键值原样合并进 httpx 请求
    request_headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True


class CrawlerConfig(BaseModel):
    mock: bool = True
    timeout_seconds: int = 20
    max_pages: int = 2
    max_items_per_site: int = 20
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36"
    )
    sites: list[SiteConfig] = Field(default_factory=list)
    # ---- 详情页正文抽取（列表页只给标题摘要，正文靠这一层补）----
    detail_enabled: bool = True
    # 每站每轮最多补几条正文：控时间，也控对目标站点的请求量
    # 单站单轮新增实测上限 20 条；合肥站列表摘要只有 7～8 字碎片，覆盖不足等于碎片进文档
    detail_max_per_site: int = 24
    # 抽取阶段字数上限（之后还会按 doc.max_chars_per_item 统一截断）
    detail_max_chars: int = 1200
    # 抓详情页的请求间隔（秒），比列表页更保守
    detail_delay_seconds: float = 0.25
    # 单站详情补抓总时间预算（秒）：防止某站半死不活逐条卡满超时、拖垮整轮同步请求
    detail_site_budget_seconds: float = Field(default=45.0, gt=0)
    # JSON 接口遇到网宿类 WAF 的 HTML 动态质询页时，用本机可用浏览器过一次质询取 Cookie 重试；
    # 无浏览器（如纯 exe 离线包）自动跳过并保持中文失败提示 + 保留 partial，不静默当 0 命中。
    waf_auto_cookie: bool = True
    waf_cookie_wait_seconds: float = Field(default=3.5, ge=0.5, le=30.0)


class AppSection(BaseModel):
    name: str = "AI-Bid-Agent"
    port: int = 8000
    output_dir: str = "output"
    db_path: str = "data/bidagent.db"
    # 演示模式：评委看得见完整界面与数据，但点不出副作用——
    # 禁掉 /push/test、/fingerprints/clear、任务删除与定时注册（抓取与出文档保留，那是核心演示）
    demo_mode: bool = False


class DocSection(BaseModel):
    # 中文用宋体，英文用 Times New Roman
    font_cn: str = "宋体"
    font_en: str = "Times New Roman"
    max_chars_per_item: int = 600


class ScheduleSection(BaseModel):
    enabled: bool = True
    timezone: str = "Asia/Shanghai"

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        tz = (value or "").strip()
        if not tz:
            raise ValueError("schedule.timezone 不能为空（请填 IANA 时区名，如 Asia/Shanghai）")
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"schedule.timezone 时区无效：{tz}（请填 IANA 时区名，如 Asia/Shanghai、UTC）"
            ) from exc
        return tz


class LlmSection(BaseModel):
    """意图解析 LLM。key 属敏感项：放 config/secrets.yaml 的 intent.llm 下，或环境变量。"""

    api_key: str = ""
    base_url: str = "https://api.deepseek.com/v1"  # OpenAI 兼容协议，豆包/千问只改这里
    model: str = "deepseek-chat"  # 豆包填推理接入点 ID（ep- 开头）
    timeout_seconds: float = 30.0


class IntentSection(BaseModel):
    # rule = 正则规则（默认，不烧钱不吃 key）
    # llm = 全部走大模型，不可用时自动回退 rule
    # hybrid = 规则先行，仅当规则拿不准（关键词缺失/疑似有频率但没解出 cron）才调模型补空缺
    parser: str = "rule"
    llm: LlmSection = Field(default_factory=LlmSection)


class EmailPushSection(BaseModel):
    """SMTP 邮件推送。授权码等敏感项放 config/secrets.yaml（gitignore），启动时合并覆盖。"""

    enabled: bool = False
    # 留空则按发件邮箱域名自动推断（qq/163/126/gmail/outlook 等）
    smtp_host: str = ""
    smtp_port: int = 0  # 0 = 自动（465 走 SSL，587 走 STARTTLS）
    username: str = ""
    password: str = ""
    from_addr: str = ""  # 留空 = username
    to_addrs: list[str] = Field(default_factory=list)
    max_items_in_digest: int = 8
    timeout_seconds: int = 20


class WebhookChannelSection(BaseModel):
    """群机器人通道（飞书 / 钉钉）。webhook 地址与加签密钥属敏感项：
    放 config/secrets.yaml（gitignore）或环境变量，config.yaml 保持空壳。"""

    enabled: bool = False
    webhook_url: str = ""
    secret: str = ""  # 机器人「加签」密钥；未启用加签时留空
    max_items_in_digest: int = 5
    timeout_seconds: float = 15.0


class PushSection(BaseModel):
    email: EmailPushSection = Field(default_factory=EmailPushSection)
    feishu: WebhookChannelSection = Field(default_factory=WebhookChannelSection)
    dingtalk: WebhookChannelSection = Field(default_factory=WebhookChannelSection)


class ReminderSection(BaseModel):
    """投标截止提醒：每天定时检查已见公告，按配置的提前天数通过已有推送渠道提醒一次。

    S7：默认档位 [7, 3, 1, 0]（含 T-0 当天「今天截止」）；停机错过某档位 t 时，
    次日（剩余 t-1 天）且 t 尚未成功送达会补发一次，同天同通道不重复。
    """

    enabled: bool = True
    hour: int = Field(default=8, ge=0, le=23)
    minute: int = Field(default=30, ge=0, le=59)
    # 空列表允许且等价于「不提醒」：AppContext 看到空列表不会注册定时提醒任务。
    # 上限 30 与 main._reminder_tiers 的运行时口径一致，避免「校验放行但运行忽略」。
    days_before: list[Annotated[int, Field(ge=0, le=30)]] = Field(default_factory=lambda: [7, 3, 1, 0])

    @field_validator("days_before")
    @classmethod
    def _check_days_before(cls, value: list[int]) -> list[int]:
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or not 0 <= item <= 30:
                raise ValueError(
                    f"reminder.days_before 元素须为 0~30 的整数，收到：{item!r}（0 表示当天提醒）"
                )
        return value


class SummarySection(BaseModel):
    """新增条目的模型摘要。凭据沿用 intent.llm；这里的三个凭据字段留空即沿用，
    只有想「解析用便宜模型、摘要用强模型」时才需要填。"""

    enabled: bool = True
    max_picks: int = 3  # 最多挑几条重点
    max_items_in_prompt: int = 20  # 送进模型的最大条目数（超出的不进 prompt）
    timeout_seconds: float = 60.0  # 摘要比解析费 token，推理模型首句思考时间长
    api_key: str = ""  # 留空 = 沿用 intent.llm.api_key
    base_url: str = ""  # 留空 = 沿用 intent.llm.base_url
    model: str = ""  # 留空 = 沿用 intent.llm.model


class JudgeSection(BaseModel):
    """投标资格条件核对（AI 判断层）。阶段一为纯规则初筛：不调模型、零成本。

    enabled 默认关：旧配置、评委离线包、公网沙箱的行为都不变，只有显式打开的实例才出资格核对。
    profile_path 指向企业资质画像（已 gitignore）；文件不存在时只抽「招标资格要求清单」，不判断能否投标。
    """

    enabled: bool = False
    profile_path: str = "config/company_profile.yaml"
    max_items_per_notice: int = Field(default=40, ge=1, le=200)  # 单条公告最多保留多少条资格条款，防快照膨胀


class AppConfig(BaseModel):
    app: AppSection = Field(default_factory=AppSection)
    crawler: CrawlerConfig = Field(default_factory=CrawlerConfig)
    intent: IntentSection = Field(default_factory=IntentSection)
    doc: DocSection = Field(default_factory=DocSection)
    schedule: ScheduleSection = Field(default_factory=ScheduleSection)
    push: PushSection = Field(default_factory=PushSection)
    reminder: ReminderSection = Field(default_factory=ReminderSection)
    summary: SummarySection = Field(default_factory=SummarySection)
    judge: JudgeSection = Field(default_factory=JudgeSection)

    # ---- 路径解析：配置里写相对路径，统一落到项目根下 ----
    def output_path(self) -> Path:
        return self._resolve(self.app.output_dir)

    def db_path(self) -> Path:
        return self._resolve(self.app.db_path)

    def judge_profile_path(self) -> Path:
        return self._resolve(self.judge.profile_path)

    @staticmethod
    def _resolve(raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else BASE_DIR / p

    def enabled_sites(self) -> list[SiteConfig]:
        return [s for s in self.crawler.sites if s.enabled]


SECRETS_PATH = CONFIG_PATH.parent / "secrets.yaml"
SECRETS_BACKUP_PATH = CONFIG_PATH.parent / "secrets.yaml.bak"

# 关键凭据字段的取值路径（点号分隔）。漂移检查逐项比对：备份里有值而当前为空 = 疑似误删。
_SECRETS_KEY_FIELDS = (
    "push.email.username",
    "push.email.password",
    "push.email.to_addrs",
    "push.feishu.webhook_url",
    "push.feishu.secret",
    "push.dingtalk.webhook_url",
    "push.dingtalk.secret",
    "intent.llm.api_key",
)


def _yaml_at(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError):
        return {}


def _field_value(data: dict, dotted: str):
    node = data
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _has_value(value) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, dict)):
        return len(value) > 0
    return bool(str(value).strip())


def backup_secrets(path: Path | None = None, backup_path: Path | None = None) -> bool:
    """把当前 secrets.yaml 复制为 .bak（启动时的「最后完好快照」）。

    只在文件能正常解析时才覆盖备份——坏文件不许污染最后一份好备份。
    容器内 secrets.yaml 为只读挂载，写备份会失败，由调用方吞掉并记日志。
    """
    src = path or SECRETS_PATH
    dst = backup_path or SECRETS_BACKUP_PATH
    if not src.exists():
        return False
    try:
        _yaml_at(src)  # 解析失败会在上面抛/回空，这里不拦；空文件也不值得备份
        data = _yaml_at(src)
        if not data:
            return False
        import shutil

        shutil.copy2(src, dst)
        return True
    except OSError:
        return False


def check_secrets_drift(path: Path | None = None, backup_path: Path | None = None) -> list[str]:
    """对比当前文件与 .bak：备份里有值、当前为空的字段 = 疑似被误删，返回告警列表。

    命中时**不要**再用当前文件覆盖备份（backup_secrets 会跳过），最后一份好备份得以保留。
    """
    cur = _yaml_at(path or SECRETS_PATH)
    bak = _yaml_at(backup_path or SECRETS_BACKUP_PATH)
    if not bak or not cur:
        return []
    lost = []
    for field in _SECRETS_KEY_FIELDS:
        if _has_value(_field_value(bak, field)) and not _has_value(_field_value(cur, field)):
            lost.append(field)
    return lost


def run_secrets_housekeeping(log) -> None:
    """启动时的凭据例行维护：先查漂移，无漂移才刷新备份。绝不抛异常影响启动。"""
    try:
        drift = check_secrets_drift()
        if drift:
            log.warning(
                "secrets.yaml 疑似被误删字段（.bak 里有值而当前为空）：%s。"
                "如属误删，把 config/secrets.yaml.bak 复制回 secrets.yaml 即可恢复；"
                "如属有意清空，删除 .bak 后重启即重建备份",
                "、".join(drift),
            )
            return
        if backup_secrets():
            log.info("凭据快照已更新: config/secrets.yaml.bak")
    except Exception:  # 例行维护不许影响启动
        log.debug("凭据快照维护跳过", exc_info=True)

# 环境变量通道：优先级最高，用于容器/CI/临时覆盖——凭据不落盘。
# 本机双击启动（启动.bat）拿不到临时 shell 变量，持久化需 setx（写入用户环境，随账户长期存在）。
ENV_SMTP_ENABLED = "BIDAGENT_SMTP_ENABLED"
ENV_SMTP_USERNAME = "BIDAGENT_SMTP_USERNAME"
ENV_SMTP_PASSWORD = "BIDAGENT_SMTP_PASSWORD"
ENV_SMTP_TO = "BIDAGENT_SMTP_TO"  # 逗号/分号/空白分隔，可多个收件人

ENV_LLM_API_KEY = "BIDAGENT_LLM_API_KEY"
ENV_LLM_BASE_URL = "BIDAGENT_LLM_BASE_URL"
ENV_LLM_MODEL = "BIDAGENT_LLM_MODEL"
ENV_DEMO_MODE = "BIDAGENT_DEMO_MODE"


def _env_demo_override() -> dict:
    """公网演示形态开关：容器 compose 层注入 BIDAGENT_DEMO_MODE=1 即强制开演示沙箱，不改挂载的 config.yaml。"""
    raw = os.getenv(ENV_DEMO_MODE, "").strip().lower()
    if not raw:
        return {}
    if raw in {"1", "true", "yes", "on"}:
        return {"demo_mode": True}
    if raw in {"0", "false", "no", "off"}:
        return {"demo_mode": False}
    raise ValueError(f"环境变量 {ENV_DEMO_MODE} 取值无效：{os.getenv(ENV_DEMO_MODE)}（仅支持 1/true/yes/on 或 0/false/no/off）")


def _env_push_overrides() -> dict:
    """只收集真正设置过的键，没设的键不参与覆盖（避免空字符串把文件里的值冲掉）。"""
    out: dict = {}
    raw_enabled = os.getenv(ENV_SMTP_ENABLED)
    if raw_enabled and raw_enabled.strip():
        out["enabled"] = raw_enabled.strip().lower() in {"1", "true", "yes", "on"}
    for env_name, key in ((ENV_SMTP_USERNAME, "username"), (ENV_SMTP_PASSWORD, "password")):
        value = os.getenv(env_name)
        if value and value.strip():
            out[key] = value.strip()
    raw_to = os.getenv(ENV_SMTP_TO)
    if raw_to and raw_to.strip():
        parts = [p for p in re.split(r"[,;，；\s]+", raw_to.strip()) if p]
        if parts:
            out["to_addrs"] = parts
    return out


def credential_source() -> str:
    """凭据当前来自哪里——启动日志与排障用，不打印具体值。"""
    if os.getenv(ENV_SMTP_PASSWORD, "").strip():
        return f"环境变量 {ENV_SMTP_PASSWORD}"
    if SECRETS_PATH.exists():
        return "config/secrets.yaml"
    return "config/config.yaml（明文占位，未配置真实凭据）"


def _env_llm_overrides() -> dict:
    """LLM 的环境变量通道：容器/CI 里最常用。没设的键不参与覆盖。"""
    out: dict = {}
    for env_name, key in (
        (ENV_LLM_API_KEY, "api_key"),
        (ENV_LLM_BASE_URL, "base_url"),
        (ENV_LLM_MODEL, "model"),
    ):
        value = os.getenv(env_name)
        if value and value.strip():
            out[key] = value.strip()
    return out


def llm_credential_source() -> str:
    """LLM key 当前来自哪里——启动日志与排障用，不打印具体值。"""
    if os.getenv(ENV_LLM_API_KEY, "").strip():
        return f"环境变量 {ENV_LLM_API_KEY}"
    if SECRETS_PATH.exists():
        try:
            with SECRETS_PATH.open("r", encoding="utf-8") as f:
                secrets = yaml.safe_load(f) or {}
            if (secrets.get("intent") or {}).get("llm", {}).get("api_key"):
                return "config/secrets.yaml"
        except yaml.YAMLError:
            pass
    return "未配置"


def _deep_merge(base: dict, override: dict) -> dict:
    """secrets.yaml 只该有少数敏感键，深合并进主配置，其它结构不动。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


@lru_cache(maxsize=1)
def load_config(path: Path | None = None) -> AppConfig:
    if path is None:
        # 支持通过环境变量指定配置文件（压测、多实例隔离、公网演示沙箱部署用，无需改动默认 config.yaml）
        env_cfg = (os.environ.get("BIDAGENT_CONFIG_PATH") or "").strip()
        if env_cfg:
            path = Path(env_cfg)
    target = path or CONFIG_PATH
    if not target.exists():
        # 冻结模式下用户删了 exe 旁的配置时，退回内嵌只读模板
        fallback = RESOURCE_ROOT / "config" / "config.yaml"
        if fallback.exists():
            target = fallback
        else:
            raise FileNotFoundError(f"配置文件不存在: {target}")
    with target.open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    # 密钥覆盖层：config/secrets.yaml 存在则深合并（gitignore，不入库）
    if path is None and SECRETS_PATH.exists():
        with SECRETS_PATH.open("r", encoding="utf-8") as f:
            secrets = yaml.safe_load(f) or {}
        raw = _deep_merge(raw, secrets)
    # 环境变量优先级最高：显式指定路径（测试/多环境）时不读环境，保证可复现
    if path is None:
        env_overrides = _env_push_overrides()
        if env_overrides:
            raw = _deep_merge(raw, {"push": {"email": env_overrides}})
        llm_overrides = _env_llm_overrides()
        if llm_overrides:
            raw = _deep_merge(raw, {"intent": {"llm": llm_overrides}})
        demo_override = _env_demo_override()
        if demo_override:
            raw = _deep_merge(raw, {"app": demo_override})
    try:
        return AppConfig.model_validate(raw)
    except ValidationError as exc:
        # 直接抛 pydantic 英文堆栈，用户改 config.yaml 时很难一眼定位是哪一行写错
        raise ValueError(_format_validation_error(target, exc)) from exc


def _format_validation_error(source: Path, exc: ValidationError) -> str:
    """把 pydantic 错误列表压成中文可读的「字段路径：原因」逐行文本（ValueError）。"""
    lines = [f"配置校验失败（{source}），请检查以下 {exc.error_count()} 处："]
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "(根节点)"
        ctx = err.get("ctx") or {}
        etype = err.get("type", "")
        orig = ctx.get("error")
        if orig is not None:
            reason = str(orig)
        elif "ge" in ctx:
            reason = f"取值不能小于 {ctx['ge']}"
        elif "gt" in ctx:
            reason = f"取值必须大于 {ctx['gt']}"
        elif "le" in ctx:
            reason = f"取值不能大于 {ctx['le']}"
        elif "lt" in ctx:
            reason = f"取值必须小于 {ctx['lt']}"
        elif etype in ("int_parsing", "int_type"):
            reason = "必须是整数"
        elif etype == "missing":
            reason = "缺少必填项"
        else:
            reason = str(err.get("msg", "格式不合法"))
        lines.append(f"  - {loc}：{reason}")
    return "\n".join(lines)
