/** 后端接口的数据形状，与 app/models.py 的 to_dict() 输出一一对应。 */

export interface ParsedIntent {
  raw_query: string
  keyword: string
  region: string | null
  time_range_text: string | null
  start_date: string | null
  end_date: string | null
  cron: string | null
  frequency_text: string | null
  sites: string[]
  parser: string
  /** S1：标题排除词，默认空＝不排除 */
  exclude_keywords?: string[]
  /** S1：阶段偏好（如「招标中」），默认空＝不限阶段 */
  stage_filter?: string[]
}

/** E1：GET /api/pipeline/progress 返回的进程内实时进度快照 */
export interface PipelineProgress {
  running: boolean
  stage: string | null
  step_index: number
  sites_total: number
  sites_done: number
  query: string
  started_at: number | null
  elapsed_seconds: number
}

export interface Notice {
  source_code: string
  source_name: string
  title: string
  url: string
  publish_date: string
  content: string
  fingerprint: string
  is_new: boolean
  fields?: Record<string, string>
  judge?: JudgeResult | null
}

export interface SummaryPick {
  index: number
  title: string
  url: string
  source_name: string
  publish_date: string
  /** 规则速览（mode="rule"）没有这两项，改用 fields_brief */
  why?: string
  risk?: string
  /** S11：规则速览每条的「预算 120万元」这类字段短句 */
  fields_brief?: string
}

/** 摘要结果：S11 起 mode=rule 表示未使用模型、只按字段完整度整理 */
export interface SummaryResult {
  /** model = 大模型生成；rule = 规则整理（无 key / 模型失败时兜底） */
  mode?: 'model' | 'rule'
  overview: string
  picks: SummaryPick[]
  model: string | null
  items_considered: number
  items_total: number
  truncated: boolean
}

/** 资格初筛单条结论（七十八轮）：quote 恒为原文连续切片 */
export interface JudgeItem {
  index: number
  clause_index: number
  package_scope: string
  heading: string
  clause_type: string
  subject: string
  operator_value: string
  precondition: string
  clause: string
  verdict: string
  reason: string
  start: number
  end: number
}

export interface JudgeResult {
  total: number
  summary: Record<string, number>
  profile_name: string
  profile_hash: string
  now_year: number
  disclaimer: string
  items: JudgeItem[]
}

export interface JudgeStats {
  notices: number
  clauses: number
  pass: number
  likely: number
  risk: number
}

export interface StageItem {
  title: string
  stage: string
  date: string
  url: string
  fingerprint: string
  is_new: boolean
  source_name: string
  content: string
  fields?: Record<string, string>
  /** S4：classify_stage 阶段口径（招标中/更正答疑/结果公示等） */
  stage_kind?: string
  deadline?: string
  deadline_changed?: boolean
  judge?: JudgeResult | null
}

export interface TimelinePoint {
  date: string
  stage: string
  stage_kind: string
  title: string
  url: string
  deadline: string
  deadline_changed: boolean
}

/** 读侧聚合：同一项目的招标/更正/中标/见证书并成一组，只影响展示 */
export interface ProjectGroup {
  key: string
  title: string
  count: number
  has_new: boolean
  latest_date: string
  sources: string[]
  stages: StageItem[]
  /** S3：按项目编号归并时带出编号，未命中编号为空串 */
  project_no?: string
  /** S4：时间线摘要（仅多阶段组给非空标签） */
  earliest_tender_date?: string
  latest_clarify_date?: string
  extended?: boolean
  deadline_changed?: boolean
  timeline?: TimelinePoint[]
}

export interface PipelineResult {
  query: string
  intent: ParsedIntent
  fetched: number
  fresh: number
  deduplicated: number
  /** S1：被排除词/阶段偏好筛除的条数（未占用已见指纹） */
  filtered?: number
  detail_fetched: number
  doc_path: string | null
  /** D6：仅历史回看返回——快照记录的 Word 是否还在产物目录里 */
  doc_exists?: boolean
  scheduled_job: string | null
  items: Notice[]
  /** 按项目归并后的展示视图；items 仍按条计，去重与推送口径不变 */
  groups?: ProjectGroup[]
  warnings: string[]
  /** 站点没抓到这类「本轮结果不完整」的问题：与 warnings 分开，界面才能按字段分色 */
  failures?: string[]
  notes: string[]
  pushed_to?: string[]
  summary?: SummaryResult | null
  /** 按查询命中统计（读侧视图）：全局指纹仍只提醒一次，这里给出该检索条件下的累计命中条数 */
  query_stats?: {
    matched_now: number
    query_total: number
    fresh_global?: number
  }
  judge_stats?: JudgeStats | null
}

export interface SiteInfo {
  code: string
  name: string
  enabled: boolean
  needs_login: boolean
  /** S2：占位站（配了但没真接入的示例站点），与「默认停用」区分 */
  placeholder?: boolean
}

export interface PushStatus {
  enabled: boolean
  ready: boolean
  username: string
  recipients: number
}

/** 群机器人通道状态（飞书 / 钉钉），后端 push_webhook 数组元素 */
export interface WebhookStatus {
  kind: 'feishu' | 'dingtalk'
  label: string
  enabled: boolean
  ready: boolean
  signed: boolean
}

export interface Health {
  status: string
  version?: string
  mock: boolean
  demo_mode: boolean
  parser: string
  sites: SiteInfo[]
  fingerprints: number
  scheduled_jobs: number
  output_dir: string
  push?: PushStatus
  push_webhook?: WebhookStatus[]
  /** 摘要模型是否启用；exe 未配密钥时为 { enabled: false, model: null } */
  summary?: { enabled: boolean; model: string | null }
  judge?: { enabled: boolean; profile: string | null }
  reminder?: { enabled: boolean; hour: number; minute: number; days_before: number[] }
  /** 浏览器组件（ccgp 等 playwright 站点用）；exe 形态为 available: false */
  browsers?: { available: boolean; reason: string }
  /** 最近一轮运行：ok / partial（部分站没抓到）/ failed / skipped（撞锁让路） */
  last_run?: {
    ts: string
    query: string
    fetched: number
    fresh: number
    has_doc: number
    warnings: number
    status: string | null
    error: string | null
  } | null
  /** 从最近一条往前数的连续失败轮次；用于判断「是不是已经很久没跑成」 */
  consecutive_failures?: number
  /** 近 72 小时内有 Word 生成失败或未送达的条目汇总（D5 补推按钮数据源） */
  pending_delivery?: { items: number; by_channel?: Record<string, number>; hours?: number }
}

export interface JobLastRun {
  id: number
  ts: string
  fetched: number
  fresh: number
  has_doc: number
  warnings: number
  status: string | null
  error: string | null
  has_result: number
}

export interface Job {
  id: string
  query: string
  cron: string
  /** S9 订阅级推送通道：空＝跟随全局；all / email / webhook / none */
  push_channels?: string
  next_run: string | null
  paused: boolean
  last_run?: JobLastRun | null
  /** 非空表示上次计划触发疑似因停机错过，可一键立即执行补跑（D7） */
  missed_scheduled_at?: string | null
}

/** S6 截止提醒预览条目（GET /api/reminders/preview） */
export interface ReminderPreviewItem {
  fingerprint: string
  title: string
  url: string
  source: string
  deadline: string
  days_left: number
  label: string
  brief: string
  line: string
  channels?: string[]
}

export interface ReminderPreview {
  date: string
  is_today: boolean
  enabled: boolean
  hour: number
  minute: number
  days_before: number[]
  channels: { key: string; label: string; enabled: boolean; count: number; items: ReminderPreviewItem[] }[]
  items: ReminderPreviewItem[]
  count: number
}

/** 最近一轮运行的持久化记录，has_result=1 时可点开回看完整快照 */
export interface HistoryRecent {
  id: number
  ts: string
  query: string
  fetched: number
  fresh: number
  deduplicated: number
  has_doc: number
  parser: string
  warnings: number
  status: string | null
  error: string | null
  has_result: number
}

/** S10：最近运行一页（带总数与翻页参数） */
export interface HistoryPage {
  items: HistoryRecent[]
  total: number
  limit: number
  offset: number
}

export interface FileItem {
  name: string
  size: number
  modified: number
  url: string
}

/** 按日聚合的运行统计（缺数日期由后端补零） */
export interface HistoryDaily {
  date: string
  runs: number
  fetched: number
  fresh: number
  deduplicated: number
  docs: number
}
