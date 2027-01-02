<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import echarts from './echarts'
import type { EChartsType } from 'echarts/core'
import { api } from './api'
import JudgeTable from './components/JudgeTable.vue'
import type {
  FileItem,
  Health,
  HistoryDaily,
  HistoryRecent,
  Job,
  JudgeResult,
  ParsedIntent,
  PipelineProgress,
  PipelineResult,
  ProjectGroup,
  ReminderPreview,
  SiteInfo,
  StageItem,
} from './types'

// 默认示例与离线包启用的合肥站点对齐：三条均经真站实测有结果，
// 避免评委点「上海/北京」示例拿到合肥站点公告而产生地域口径误解（v1.7.1 离线包内嵌示例仍为旧文案）。
const EXAMPLES = [
  '最近3个月的合肥云平台采购',
  '最近3个月的合肥电脑采购',
  '最近1个月的合肥服务器，只要招标公告不要中标',
]

// 全链路流程轨道：activeStep 来自后端真实阶段（E1），不再按 1.2 秒自己往前走
const PIPE_STEPS = ['意图解析', '多源抓取', '清洗去重', '项目聚合', 'Word 生成', '定时推送']
const activeStep = ref(-1)
const pipeProgress = ref<PipelineProgress | null>(null)
const pipeNotice = ref('')
let pipeTimer: number | undefined

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
const _now = new Date()
const todayLabel = `${_now.getFullYear()}年${_now.getMonth() + 1}月${_now.getDate()}日 · ${WEEKDAYS[_now.getDay()]}`

// 数据色盘：朱砂 / 黛青 / 琥珀 / 墨蓝 / 石墨，只服务图表、KPI 与状态
const CHART_COLORS = ['#b3412b', '#2f6266', '#b0822c', '#35506b', '#7a7f86']

const health = ref<Health | null>(null)
const retryingDelivery = ref(false)
const deliveryMsg = ref('')
const deliveryOk = ref(false)
const isDemoMode = computed(() => Boolean(health.value?.demo_mode))
const judgeEnabled = computed(() => Boolean(health.value?.judge?.enabled))

// 资格核对小工具（粘贴公告原文或已接入站点链接，只读不推送、不改动结果）
const previewInput = ref('')
const previewLoading = ref(false)
const previewError = ref('')
const previewJudge = ref<JudgeResult | null>(null)

async function runJudgePreview() {
  const raw = previewInput.value.trim()
  previewError.value = ''
  if (!raw) {
    previewError.value = '请先粘贴公告正文或公告链接'
    return
  }
  previewLoading.value = true
  try {
    const isUrl = /^https?:\/\/\S+$/i.test(raw) && !/\s/.test(raw)
    const data = await api.judgePreview(isUrl ? { url: raw } : { text: raw })
    previewJudge.value = data.judge
  } catch (err) {
    previewJudge.value = null
    previewError.value = err instanceof Error ? err.message : '资格核对失败，请稍后重试'
  } finally {
    previewLoading.value = false
  }
}

// 结果区整宽资格核对面板：按指纹选中某条公告，默认回退到第一条有资格条款的公告
const activeJudgeFp = ref('')
const judgePanelEl = ref<HTMLElement | null>(null)

const judgeEntries = computed(() => {
  const out: Array<{ key: string; label: string; sub: string; judge: JudgeResult }> = []
  for (const g of result.value?.groups ?? []) {
    for (const s of g.stages) {
      if (s.judge && s.judge.total > 0) {
        out.push({
          key: s.fingerprint,
          label: g.title,
          sub: `${s.stage}${s.date ? ` · ${s.date.slice(5)}` : ''}`,
          judge: s.judge,
        })
      }
    }
  }
  return out
})

const activeJudgeEntry = computed(
  () => judgeEntries.value.find((e) => e.key === activeJudgeFp.value) || judgeEntries.value[0] || null,
)

function openJudgeEntry(key: string) {
  activeJudgeFp.value = key
  nextTick(() => judgePanelEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
}
const backendDown = ref(false)
const query = ref('')
const intent = ref<ParsedIntent | null>(null)
const result = ref<ParsedResult | null>(null)
const tasks = ref<Job[]>([])
const files = ref<FileItem[]>([])
const recentRuns = ref<HistoryRecent[]>([])
const recentTotal = ref(0)
const recentOffset = ref(0)
const RECENT_PAGE = 8
const recentQ = ref('')
const recentStatus = ref('')
// 正在回看的历史轮次；null = 当前展示的是本轮刚跑出的结果
const viewingRunId = ref<number | null>(null)
const busyTask = ref<Record<string, string>>({})
const writeDoc = ref(true)
const schedule = ref(true)
const loading = reactive({ parse: false, run: false, meta: false, push: false, replay: false, export: false })
const error = ref('')
// 报错条在输入卡正下方（不在卡内）。点完按钮视线常已落到下面的结果区，而失败时结果区不会出现，
// 所以条一出现就把它带进视野；已经在视野内就不动，免得页面无故跳动
const errorEl = ref<HTMLParagraphElement | null>(null)
watch(error, async (message) => {
  if (!message) return
  await nextTick()
  const el = errorEl.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  if (rect.top < 0 || rect.bottom > window.innerHeight) el.scrollIntoView({ block: 'center' })
})
const pushMsg = ref('')
const pushOk = ref(false)

type ParsedResult = PipelineResult

/** S11：规则速览（无 key / 模型失败兜底）与模型摘要的标签、字段、免责话术都不同，界面必须分得出来 */
const summaryIsRule = computed(() => result.value?.summary?.mode === 'rule')

// S2：顶栏口径是「已校准可用」——enabled 且不需要登录的站点。
// 占位站（placeholder）与默认停用单列进 tooltip，免得把「这个没开」读成「覆盖得少」。
const calibratedSites = computed(
  () => health.value?.sites.filter((s) => s.enabled && !s.needs_login && !s.placeholder).length ?? 0,
)
const siteSummaryTitle = computed(() => {
  const sites: SiteInfo[] = health.value?.sites ?? []
  if (!sites.length) return ''
  const label = (s: SiteInfo) =>
    s.placeholder ? '占位未接入' : s.needs_login ? '需登录未接' : s.enabled ? '已校准可用' : '默认停用'
  const grouped: Record<string, string[]> = {}
  for (const s of sites) (grouped[label(s)] ||= []).push(s.name)
  return Object.entries(grouped)
    .map(([k, v]) => `${k}：${v.join('、')}`)
    .join('\n')
})

// 上一轮跑成什么样：失败、跳过与「今天没有公告」不能长得一样。
// 推送规则是「无新增就不发」，所以收件箱里分不出这三者，只能在这里说清楚。
const runAlert = computed<{ cls: string; text: string; detail: string } | null>(() => {
  const run = health.value?.last_run
  if (!run) return null
  const at = (run.ts || '').replace('T', ' ').slice(0, 16)
  const err = (run.error || '').trim()
  const streak = health.value?.consecutive_failures ?? 0
  if (run.status === 'failed') {
    const tail = streak > 1 ? `，已连续 ${streak} 轮失败` : ''
    return {
      cls: 'run-alert-failed',
      text: `上一次运行失败（${at}）：${err || '原因未记录'}${tail}`,
      detail: '常见原因：站点改版或 WAF 拦截、网络不可用、浏览器内核缺失。这不是「今天没有公告」。',
    }
  }
  if (run.status === 'partial') {
    return {
      cls: 'run-alert-warn',
      text: `上一次运行（${at}）有站点没抓到：${err || '见下方提示'}`,
      detail: '结果不完整——「0 新增」不能当成「今天没有新公告」。',
    }
  }
  if (run.status === 'skipped') {
    return {
      cls: 'run-alert-skip',
      text: `上一次到点被跳过（${at}）：${err || '上一轮仍在执行'}`,
      detail: '不是故障，只是这一轮没跑；下一轮到点会照常执行。',
    }
  }
  return null
})

// ---------------- 顶栏三个状态 + 「更多状态」面板 ----------------
// 顶栏只回答三件事：后端连没连上、模型接没接入、推送通不通。
// 站点数 / 指纹数 / 定时数 / 各通道明细与操作按钮收进展开面板，首屏不再被系统自述占满。

type TagState = { cls: string; text: string; title: string }
type PushChannel = { name: string; on: boolean; ready: boolean; lack: string; text: string }

const settingsOpen = ref(false)
const confirmEl = ref<HTMLDialogElement | null>(null)

const backendTag = computed<TagState>(() => {
  const h = health.value
  if (!h) {
    return backendDown.value
      ? { cls: 'tag-warn', text: '后端未连接', title: '请确认服务已启动' }
      : { cls: 'tag-muted', text: '连接中…', title: '' }
  }
  if (h.demo_mode) {
    const title = '写操作已禁用：推送自测 / 提醒试发 / 修改与删任务 / 补推与清指纹' + (h.mock ? '；当前为内置演示数据' : '')
    return { cls: 'tag-warn', text: '演示模式·只读', title }
  }
  if (h.mock) return { cls: 'tag-warn', text: 'MOCK 演示数据', title: '当前使用内置演示数据，不是真实站点抓取' }
  return { cls: 'tag-ok', text: '真实抓取', title: '数据来自真实站点' }
})

const modelTag = computed<TagState>(() => {
  const h = health.value
  if (!h) return { cls: 'tag-muted', text: '模型 —', title: '' }
  const parseLlm = h.parser === 'hybrid'
  const summarize = !!h.summary?.enabled
  const detail = `意图解析：${parserLabel(h.parser)}；摘要：${summarize ? h.summary?.model || '已启用' : '未启用'}`
  if (parseLlm && summarize) return { cls: 'tag-ok', text: '模型已接入', title: detail }
  if (parseLlm || summarize) return { cls: 'tag-warn', text: '模型部分可用', title: detail }
  // 演示实例不配 key 是设计内的降级：规则解析兜底本身就是能力，别让它在首屏读成「功能没做完」
  if (h.demo_mode)
    return { cls: 'tag-muted', text: '规则解析·未配模型', title: `${detail}；演示实例默认用规则解析兜底，填 key 后自动切到 hybrid` }
  return { cls: 'tag-muted', text: '模型未接入', title: `${detail}；配置大模型密钥后启用` }
})

const pushChannels = computed<PushChannel[]>(() => {
  const h = health.value
  if (!h) return []
  const list: PushChannel[] = []
  if (h.push) list.push({ name: '邮件', on: h.push.enabled, ready: h.push.ready, lack: '缺凭据', text: '' })
  for (const w of h.push_webhook ?? []) {
    list.push({ name: w.label, on: w.enabled, ready: w.ready, lack: '缺地址', text: '' })
  }
  for (const c of list) c.text = !c.on ? `${c.name}未启用` : c.ready ? `${c.name}就绪` : `${c.name}${c.lack}`
  return list
})

const pushTag = computed<TagState>(() => {
  const on = pushChannels.value.filter((c) => c.on)
  if (!health.value || !on.length) return { cls: 'tag-muted', text: '推送未启用', title: '邮件与群机器人都未启用' }
  const ready = on.filter((c) => c.ready)
  const text =
    on.length === 1 ? (ready.length ? `${on[0].name}就绪` : `${on[0].name}${on[0].lack}`) : `推送通道 ${ready.length}/${on.length} 就绪`
  return {
    cls: ready.length === on.length ? 'tag-ok' : 'tag-warn',
    text,
    title: pushChannels.value.map((c) => c.text).join('；'),
  }
})

// ---------------- 首跑配置引导 ----------------
// 首次打开（exe 裸模板 / 仓库默认配置）顶栏一片黄，是「还没配」而不是「坏了」。
// 这里直接把缺什么、去哪个文件的哪个键填写出来，不让使用者去猜。
// 点过「知道了」按 localStorage 记住，之后不再挡视线。
const SETUP_KEY = 'bidagent.setupDismissed'
const setupDismissed = ref(localStorage.getItem(SETUP_KEY) === '1')

const setupHints = computed<string[]>(() => {
  const h = health.value
  if (!h) return []
  // 演示实例是一份「故意不配真实凭据」的开箱配置（demo_mode 来自 config 或 BIDAGENT_DEMO_MODE）。
  // 这种实例里再弹「去填 Key / 去填 webhook」，只会让看的人把设计意图误读成没配好，所以整条引导静默。
  if (h.demo_mode) return []
  const hints: string[] = []
  if (h.parser !== 'hybrid')
    hints.push('意图解析还没接入大模型（当前退化为规则匹配）：config\\secrets.yaml → intent.llm.api_key')
  if (!h.summary?.enabled)
    hints.push('智能摘要未启用：填好上面那把 llm Key 即可，摘要与意图解析共用一个模型')
  if (h.push?.enabled && !h.push.ready)
    hints.push('邮件缺凭据：config\\secrets.yaml → push.email 的 username / password（SMTP 授权码）/ to_addrs')
  for (const w of h.push_webhook ?? []) {
    const key = w.kind === 'feishu' ? 'push.feishu.webhook_url' : 'push.dingtalk.webhook_url'
    if (w.enabled && !w.ready) hints.push(`${w.label}缺 webhook 地址：config\\secrets.yaml → ${key}`)
  }
  if (!h.push?.enabled && !(h.push_webhook ?? []).some((w) => w.enabled))
    hints.push('推送通道全部关闭：config\\config.yaml → push 段至少启用一个（邮件 / 飞书 / 钉钉）')
  return hints
})
const setupVisible = computed(() => setupHints.value.length > 0 && !setupDismissed.value)
function dismissSetup() {
  setupDismissed.value = true
  localStorage.setItem(SETUP_KEY, '1')
}

// ---------------- 结果卡：分页、退化图表、来源短名 ----------------
// 列表墙是首屏最大的噪声源：50 条一屏只能看到 9 行，默认只铺 12 行，其余折叠。
const TABLE_PAGE = 12
const tableExpanded = ref(false)
// 读侧聚合视图：一项目一行，行内列各阶段。老后端没有 groups 字段时退回按条平铺
const resultGroups = computed<ProjectGroup[]>(() => {
  const r = result.value
  if (!r) return []
  if (r.groups) return r.groups
  return r.items.map((n) => ({
    key: n.fingerprint,
    title: n.title,
    count: 1,
    has_new: n.is_new,
    latest_date: n.publish_date,
    sources: [n.source_name],
    stages: [
      {
        title: n.title,
        stage: '公告',
        date: n.publish_date,
        url: n.url,
        fingerprint: n.fingerprint,
        is_new: n.is_new,
        source_name: n.source_name,
        content: n.content,
        fields: n.fields,
      },
    ],
  }))
})
const visibleGroups = computed(() => {
  const groups = filteredGroups.value
  return tableExpanded.value ? groups : groups.slice(0, TABLE_PAGE)
})

// ---------------- S5：结果卡读侧筛选与排序（纯前端，不改原始 result） ----------------
// 筛选片作用于「项目组」行；多片同选为「并且」关系。清空筛选与排序恢复原数组顺序。
// 注：「仅关注」片依赖 S13 星标数据源（计划排在第05轮可选，注明与 S5 联动）；
// 这里预留 pinnedOnly 过滤位与 resetResultFilters 钩子，待 S13 接入星标数据后再渲染对应按钮，避免出现永远为 0 的空片。
type GroupSortMode = 'default' | 'deadline_asc' | 'budget_desc' | 'budget_asc'
const filterOpenOnly = ref(false)
const filterHasBudget = ref(false)
const filterDueIn7 = ref(false)
const filterPinnedOnly = ref(false)
const groupSortMode = ref<GroupSortMode>('default')

function resetResultFilters() {
  filterOpenOnly.value = false
  filterHasBudget.value = false
  filterDueIn7.value = false
  filterPinnedOnly.value = false
  groupSortMode.value = 'default'
}

const hasActiveResultFilter = computed(
  () =>
    filterOpenOnly.value ||
    filterHasBudget.value ||
    filterDueIn7.value ||
    filterPinnedOnly.value ||
    groupSortMode.value !== 'default',
)

// 「仅招标中」口径：组内最新一条公告（stages 已按日期倒序）的阶段口径为「招标中」；
// 若项目已出中标结果则不再算正在招标。老历史快照缺 stage_kind 时退回标题粗判。
function isGroupOpenTender(g: ProjectGroup): boolean {
  const latest = g.stages[0]
  if (!latest) return false
  if (latest.stage_kind) return latest.stage_kind === '招标中'
  const t = latest.title || ''
  if (/中标|成交|结果|终止|废标|流标|更正|变更|答疑|合同|意向/.test(t)) return false
  return true
}

function groupHasBudget(g: ProjectGroup): boolean {
  return g.stages.some((s) => Boolean((s.fields?.budget || '').trim()))
}

// 「7 天内截止」口径：有效截止日在未来 7 天内（含今天），且项目还没出结果/终止；
// 已出结果公示/终止/合同/意向的项目，不拿历史旧投标截止冒充「7 天内可投标」
function isGroupDueIn7(g: ProjectGroup): boolean {
  const latestKind = g.stages[0]?.stage_kind || ''
  if (['结果公示', '终止废标', '合同公示', '意向公开'].includes(latestKind)) return false
  const days = groupDeadlineDaysLeft(groupDeadlineRaw(g))
  return days !== null && days >= 0 && days <= 7
}

// 预算换算成元：支持「1.2亿元 / 350万元 / 8000元」，多标包文本取最大单项金额作为排序代表值（无预算为 null）
function groupBudgetAmount(g: ProjectGroup): number | null {
  let best: number | null = null
  for (const s of g.stages) {
    const raw = (s.fields?.budget || '').replace(/,/g, '').replace(/，/g, '')
    for (const m of raw.matchAll(/([0-9]+(?:\.[0-9]+)?)\s*(亿元|万元|元)/g)) {
      const unit = m[2]
      const num = Number(m[1]) * (unit === '亿元' ? 1e8 : unit === '万元' ? 1e4 : 1)
      if (Number.isFinite(num) && (best === null || num > best)) best = num
    }
  }
  return best
}

// 组内有效截止日：取最新一条带截止时间阶段的截止（与 S4 延期改期后的新口径一致）
function groupDeadlineRaw(g: ProjectGroup): string {
  for (const s of g.stages) {
    const d = (s.fields?.deadline || s.deadline || '').slice(0, 10)
    if (/^\d{4}-\d{2}-\d{2}$/.test(d)) return d
  }
  return ''
}

function groupDeadlineDaysLeft(raw: string): number | null {
  if (!raw) return null
  const d = new Date(raw + 'T00:00:00')
  if (isNaN(d.getTime())) return null
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  return Math.round((d.getTime() - today.getTime()) / 86400000)
}

const filteredGroups = computed<ProjectGroup[]>(() => {
  const base = resultGroups.value
  const kept = base.filter((g) => {
    if (filterOpenOnly.value && !isGroupOpenTender(g)) return false
    if (filterHasBudget.value && !groupHasBudget(g)) return false
    if (filterDueIn7.value && !isGroupDueIn7(g)) return false
    if (filterPinnedOnly.value) {
      // S13 联动位：仅当组内出现已关注标记时保留；S13 落地前按钮不渲染
      if (!g.stages.some((s) => (s as StageItem & { pinned?: boolean }).pinned)) return false
    }
    return true
  })
  if (groupSortMode.value === 'default') return kept
  const decorated = kept.map((g, i) => ({ g, i }))
  decorated.sort((a, b) => {
    let diff = 0
    if (groupSortMode.value === 'deadline_asc') {
      const da = groupDeadlineRaw(a.g)
      const db = groupDeadlineRaw(b.g)
      // 无截止日期的排最后
      const ka = da || '9999-99-99'
      const kb = db || '9999-99-99'
      diff = ka.localeCompare(kb)
    } else {
      const ba = groupBudgetAmount(a.g)
      const bb = groupBudgetAmount(b.g)
      if (ba === null && bb === null) diff = 0
      else if (ba === null) diff = 1
      else if (bb === null) diff = -1
      else diff = groupSortMode.value === 'budget_desc' ? bb - ba : ba - bb
    }
    return diff !== 0 ? diff : a.i - b.i
  })
  return decorated.map((x) => x.g)
})
const freshCount = computed(() => (result.value?.items ?? []).filter((n) => n.is_new).length)
const dupCount = computed(() => (result.value?.items.length ?? 0) - freshCount.value)
// 环图的两种退化：全是新增（已看过 0）或全是已看过（新增 0）——都是一整个圆，没有可读的分割
const ringDegraded = computed(() => freshCount.value === 0 || dupCount.value === 0)
// 来源只有一个站点时，一根横条不如顶部数字里的一句「共找到 N 条」
const sourceDegraded = computed(
  () => new Set((result.value?.items ?? []).map((n) => shortSource(n.source_name))).size < 2,
)
const sourceLine = computed(() => {
  const names = [...new Set((result.value?.items ?? []).map((n) => shortSource(n.source_name)))]
  return names.join('、')
})

// 结果卡顶栏只回答投标人的四件事：有多少新公告、几个项目、最近哪个截止、文档在哪。
// 抓取/去重/正文补抓是机器的工作量，不再当标题（需要时在 title 里说）。
const openTenderCount = computed(() => resultGroups.value.filter(isGroupOpenTender).length)
const dueSoonCount = computed(() => resultGroups.value.filter(isGroupDueIn7).length)
// 同一项目前后公告的截止时间不一样：这正是「看见的都是最新版」要盯的那件事
const deadlineChangedCount = computed(
  () => resultGroups.value.filter((g) => g.deadline_changed || g.stages.some((s) => s.deadline_changed)).length,
)
// 还没过期里最早的那个截止（日期与时分分开给，日期才配当标题）；全过期或没抽到截止就为 null
const earliestDeadline = computed<{ date: string; time: string; urgent: boolean } | null>(() => {
  let best: { raw: string; date: string; time: string; urgent: boolean } | null = null
  for (const g of resultGroups.value) {
    const d = groupDeadline(g)
    if (!d || d.expired) continue
    const raw = groupDeadlineRaw(g)
    if (best && raw >= best.raw) continue
    const [date, time = ''] = d.text.split(' ')
    best = { raw, date, time, urgent: d.urgent }
  }
  return best ? { date: best.date, time: best.time, urgent: best.urgent } : null
})

// 推送通道的内部键不上屏
const CHANNEL_LABEL: Record<string, string> = { email: '邮件', feishu: '飞书群', dingtalk: '钉钉群', webhook: '群机器人' }
const pushedLabel = computed(() => (result.value?.pushed_to ?? []).map((c) => CHANNEL_LABEL[c] || c).join('、'))
// 演示模式沙箱那句话是说给运维听的（顶栏「演示模式」已经交代了状态），不进结果卡；其余备注照常
const visibleNotes = computed(() => (result.value?.notes ?? []).filter((n) => !n.startsWith('演示模式沙箱')))

// KPI 数字滚动：结果返回时从 0 滚到目标值；尊重系统的减少动态效果设置
const kpi = reactive({ fresh: 0, groups: 0, openTenders: 0 })
let kpiRafs: number[] = []
const reduceMotion = typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches

function rollNumber(target: number, apply: (v: number) => void) {
  if (reduceMotion || target <= 0) {
    apply(target)
    return
  }
  const start = performance.now()
  const dur = 700
  const tick = (now: number) => {
    const t = Math.min(1, (now - start) / dur)
    const eased = 1 - Math.pow(1 - t, 3)
    apply(Math.round(target * eased))
    if (t < 1) kpiRafs.push(requestAnimationFrame(tick))
  }
  kpiRafs.push(requestAnimationFrame(tick))
}

function animateKpis(r: ParsedResult) {
  for (const id of kpiRafs) cancelAnimationFrame(id)
  kpiRafs = []
  kpi.fresh = 0
  kpi.groups = 0
  kpi.openTenders = 0
  rollNumber(r.fresh, (v) => (kpi.fresh = v))
  rollNumber(resultGroups.value.length, (v) => (kpi.groups = v))
  rollNumber(openTenderCount.value, (v) => (kpi.openTenders = v))
}

// 执行中那一行字按后端真实阶段说人话（stage 键见后端 PIPELINE_STAGE_KEYS）
const STAGE_TEXT: Record<string, string> = {
  intent: '正在理解这句话',
  fetch: '正在查找公告',
  clean: '正在整理公告',
  aggregate: '正在归并同一项目',
  doc: '正在生成 Word',
  push: '正在发送',
}
const liveStageText = computed(() => STAGE_TEXT[pipeProgress.value?.stage || 'intent'] || '正在处理')

// 解析器枚举值不直接上屏：投标人只需要知道这句话是规则匹配的还是模型读懂的
const PARSER_LABEL: Record<string, string> = { rule: '规则匹配', hybrid: '规则 + 模型', llm: '模型理解' }
function parserLabel(p: string): string {
  return PARSER_LABEL[p] || p
}

function pipeState(i: number): string {
  if (loading.run) {
    // 请求刚发出、第一次进度还没拉回来时先亮第 1 步；之后完全以后端 step_index 为准
    const cur = activeStep.value
    if (cur < 0) return i === 0 ? 'active' : ''
    return i < cur ? 'done' : i === cur ? 'active' : ''
  }
  if (loading.parse) return i === 0 ? 'active' : ''
  if (result.value) return 'done'
  if (intent.value) return i === 0 ? 'done' : ''
  return ''
}

const trendActiveDays = computed(() => trendData.value.filter((d) => d.runs > 0).length)
const trendTotals = computed(() =>
  trendData.value.reduce((acc, d) => ({ runs: acc.runs + d.runs, fresh: acc.fresh + d.fresh }), { runs: 0, fresh: 0 }),
)

// 站点全名在表格里会被挤成三行，列表内只放短名，全名走 title
const SOURCE_SHORT: Record<string, string> = {
  合肥公共资源交易中心·工程建设: '合肥·工程',
  合肥公共资源交易中心·政府采购: '合肥·政采',
  中国政府采购网: '中国政采',
  全国公共资源交易平台: '全国平台',
  示例会员制招标网: '示例站点',
}
function shortSource(name: string): string {
  return SOURCE_SHORT[name] || (name.length > 8 ? name.slice(0, 8) + '…' : name)
}

// ---------------- 关键字段与截止提醒展示 ----------------
const FIELD_LABELS: [string, string][] = [
  ['budget', '预算'],
  ['deadline', '投标截止'],
  ['open_time', '开标时间'],
  ['buyer', '采购人'],
  ['method', '采购方式'],
]
// 仅结果类公告有的成交金额、抽到了才展示的项目编号：不计入「未提取到」提示
const OPTIONAL_FIELD_LABELS: [string, string][] = [
  ['deal_amount', '成交金额'],
  ['project_no', '项目编号'],
]
function fieldEntries(fields?: Record<string, string>): { key: string; label: string; value: string }[] {
  if (!fields) return []
  const out: { key: string; label: string; value: string }[] = []
  for (const [key, label] of [...FIELD_LABELS, ...OPTIONAL_FIELD_LABELS]) {
    const value = (fields[key] || '').trim()
    if (value) out.push({ key, label, value })
  }
  return out
}
// 抽不到的字段明确写「未提取到」：列表里只占一条灰字，不替模型猜
function missingFieldText(fields?: Record<string, string>): string {
  const missing = FIELD_LABELS.filter(([key]) => !(fields?.[key] || '').trim()).map(([, label]) => label)
  return missing.length ? `未提取到：${missing.join('、')}` : ''
}

// 同一项目取最新一条带截止时间的阶段的截止日（S4：延期/改期后按新截止展示，不拿旧日期误导）；没有就不显示
function groupDeadline(g: ProjectGroup): { text: string; days: number; urgent: boolean; expired: boolean } | null {
  const raw = groupDeadlineRaw(g)
  const days = groupDeadlineDaysLeft(raw)
  if (!raw || days === null) return null
  const full = g.stages.find((s) => (s.fields?.deadline || '').slice(0, 10) === raw)?.fields?.deadline || raw
  return { text: full.slice(5, 16), days, urgent: days >= 0 && days <= 3, expired: days < 0 }
}

const STATUS_LABEL: Record<string, string> = { ok: '完成', partial: '部分站点失败', failed: '失败', skipped: '跳过' }
function statusLabel(s?: string | null): string {
  return s ? STATUS_LABEL[s] || s : '—'
}
function statusClass(s?: string | null): string {
  if (s === 'ok') return 'tag-ok'
  if (s === 'failed') return 'tag-fail'
  if (s === 'partial' || s === 'skipped') return 'tag-warn'
  return 'tag-muted'
}
function fmtHM(hour: number, minute: number): string {
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}

// ---------------- 图表（echarts 按需注册，见 echarts.ts） ----------------

const donutEl = ref<HTMLElement | null>(null)
const barEl = ref<HTMLElement | null>(null)
const trendEl = ref<HTMLElement | null>(null)
let donutIns: EChartsType | null = null
let barIns: EChartsType | null = null
let trendIns: EChartsType | null = null
const trendData = ref<HistoryDaily[]>([])

function renderTrend() {
  if (!trendEl.value || !trendData.value.length) return
  trendIns = trendIns || echarts.init(trendEl.value)
  trendIns.setOption({
    animationDuration: 900,
    animationEasing: 'cubicOut',
    tooltip: { trigger: 'axis' },
    legend: { bottom: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { color: '#7d7568', fontSize: 12 } },
    grid: { left: 8, right: 16, top: 16, bottom: 30, containLabel: true },
    xAxis: {
      type: 'category',
      data: trendData.value.map((d) => d.date.slice(5)),
      axisLine: { lineStyle: { color: '#ddd4c3' } },
      axisTick: { show: false },
      axisLabel: { color: '#7d7568', fontSize: 12 },
    },
    yAxis: {
      type: 'value',
      minInterval: 1,
      axisLabel: { color: '#7d7568', fontSize: 12 },
      splitLine: { lineStyle: { color: '#ece5d8' } },
    },
    series: [
      {
        name: '新增',
        type: 'line',
        smooth: true,
        symbol: 'circle',
        symbolSize: 6,
        data: trendData.value.map((d) => d.fresh),
        lineStyle: { width: 2.5, color: '#b3412b' },
        itemStyle: { color: '#b3412b', borderColor: '#fffdf8', borderWidth: 1.5 },
        areaStyle: { color: 'rgba(179, 65, 43, 0.11)' },
      },
      {
        name: '运行轮次',
        type: 'bar',
        barWidth: 9,
        itemStyle: { borderRadius: [3, 3, 0, 0], color: '#d8cfbe' },
        data: trendData.value.map((d) => d.runs),
      },
    ],
  })
}

function renderCharts() {
  const r = result.value
  if (!r || !r.items.length) return
  const fresh = r.items.filter((n) => n.is_new).length
  const dup = r.items.length - fresh
  if (donutEl.value) {
    // 图表容器在 v-if="result" 里：每次执行会先把 result 置空，容器随之卸载再重建。
    // 旧实例仍绑在已卸载的节点上，直接复用会把图画到看不见的地方（第二次执行起图表空白）。
    donutIns?.dispose()
    donutIns = echarts.init(donutEl.value)
    donutIns.setOption({
      animationDuration: 820,
      animationEasing: 'cubicOut',
      tooltip: { trigger: 'item' },
      legend: { bottom: 0, icon: 'circle', itemWidth: 8, itemHeight: 8, textStyle: { color: '#7d7568', fontSize: 12 } },
      series: [{
        type: 'pie',
        radius: ['52%', '74%'],
        center: ['50%', '44%'],
        label: { show: false },
        // 扇区之间的缝用图表底色（--surface-2），不是纯白
        itemStyle: { borderRadius: 4, borderColor: '#faf5ec', borderWidth: 2 },
        data: [
          { name: '新增', value: fresh, itemStyle: { color: '#b3412b' } },
          { name: '已看过', value: dup, itemStyle: { color: '#e0d7c6' } },
        ],
      }],
    })
  }
  const bySource = new Map<string, number>()
  for (const n of r.items) {
    const key = shortSource(n.source_name)
    bySource.set(key, (bySource.get(key) || 0) + 1)
  }
  const rows = [...bySource.entries()].sort((a, b) => b[1] - a[1])
  if (barEl.value) {
    barIns?.dispose()
    barIns = echarts.init(barEl.value)
    barIns.setOption({
      animationDuration: 860,
      animationEasing: 'cubicOut',
      tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
      grid: { left: 8, right: 32, top: 10, bottom: 0, containLabel: true },
      xAxis: {
        type: 'value',
        minInterval: 1,
        axisLabel: { color: '#7d7568', fontSize: 12 },
        splitLine: { lineStyle: { color: '#ece5d8' } },
      },
      yAxis: {
        type: 'category',
        data: rows.map(([k]) => k),
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: '#47423a', fontSize: 12 },
      },
      series: [{
        type: 'bar',
        data: rows.map(([, v], i) => ({
          value: v,
          itemStyle: { borderRadius: [0, 3, 3, 0], color: CHART_COLORS[i % CHART_COLORS.length] },
        })),
        barWidth: 13,
        label: { show: true, position: 'right', color: '#47423a', fontSize: 12, fontWeight: 600 },
      }],
    })
  }
}

function onResize() {
  donutIns?.resize()
  barIns?.resize()
  trendIns?.resize()
}

watch(result, (r) => {
  tableExpanded.value = false
  resetResultFilters()
  if (r) animateKpis(r)
  nextTick(renderCharts)
})

// E1：仅在「执行全链路」请求未返回期间每 1.5 秒拉取一次后端真实进度，结束后停止
async function fetchPipeProgress() {
  try {
    const p = await api.pipelineProgress()
    if (!loading.run) return // 请求已结束，迟到的响应不再回写
    pipeProgress.value = p
    // 阶段只前进不后退，避免慢响应乱序导致轨道倒跳
    if (p.running && p.step_index > activeStep.value) activeStep.value = p.step_index
  } catch {
    // 进度轮询失败不打断主流程，轨道停在最近一次已知阶段
  }
}

function startPipePolling() {
  window.clearInterval(pipeTimer)
  void fetchPipeProgress()
  pipeTimer = window.setInterval(() => void fetchPipeProgress(), 1500)
}

function stopPipePolling() {
  window.clearInterval(pipeTimer)
  pipeTimer = undefined
}

onMounted(() => {
  window.addEventListener('resize', onResize)
  refreshMeta()
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  window.clearInterval(pipeTimer)
  for (const id of kpiRafs) cancelAnimationFrame(id)
  donutIns?.dispose()
  barIns?.dispose()
  trendIns?.dispose()
})

async function refreshMeta() {
  loading.meta = true
  try {
    health.value = await api.health()
    backendDown.value = false
    tasks.value = await api.tasks()
    files.value = await api.files()
    trendData.value = await api.historyDaily()
    await loadRecent(0)
    nextTick(renderTrend)
  } catch (e) {
    backendDown.value = true
  } finally {
    loading.meta = false
  }
}

/** S10：最近运行按条件取页。搜索/筛选条件变了就回到第一页，避免停在空页上。 */
async function loadRecent(offset: number) {
  try {
    const page = await api.historyRecent({
      limit: RECENT_PAGE,
      offset,
      q: recentQ.value,
      status: recentStatus.value,
    })
    recentRuns.value = page.items
    recentTotal.value = page.total
    recentOffset.value = page.offset
  } catch (e) {
    // 历史只是辅助面板，取不到不该把整个首页判成后端挂了
    recentRuns.value = []
    recentTotal.value = 0
  }
}

watch([recentQ, recentStatus], () => {
  loadRecent(0)
})

// D6：原文 Word 被清理或换了机器时照快照补一份（不抓站、不改指纹、不推送）
async function reexportDoc(id: number | null) {
  if (id == null) return
  error.value = ''
  loading.export = true
  try {
    const out = await api.exportHistory(id)
    if (result.value) result.value = { ...result.value, doc_path: out.doc_path, doc_exists: true }
    files.value = await api.files()
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.export = false
  }
}

async function doParse() {
  error.value = ''
  intent.value = null
  if (!query.value.trim()) {
    error.value = '先输入一句话需求'
    return
  }
  loading.parse = true
  try {
    intent.value = await api.parse(query.value)
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.parse = false
  }
}

async function doRun() {
  error.value = ''
  result.value = null
  viewingRunId.value = null
  if (!query.value.trim()) {
    error.value = '先输入一句话需求'
    return
  }
  pipeNotice.value = ''
  pipeProgress.value = null
  activeStep.value = 0
  loading.run = true
  startPipePolling()
  try {
    result.value = await api.run(query.value, writeDoc.value, schedule.value)
    intent.value = result.value.intent
    await refreshMeta()
  } catch (e) {
    if ((e as Error & { status?: number }).status === 409) {
      pipeNotice.value = '上一轮进行中'
    }
    error.value = (e as Error).message
  } finally {
    loading.run = false
    stopPipePolling()
    activeStep.value = -1
  }
}

async function replayRun(id: number) {
  error.value = ''
  loading.replay = true
  try {
    const snap = await api.historyResult(id)
    result.value = snap
    intent.value = snap.intent
    viewingRunId.value = id
    await nextTick()
    document.querySelector('.card-result')?.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' })
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.replay = false
  }
}

async function toggleTask(j: Job) {
  error.value = ''
  const action = j.paused ? 'resume' : 'pause'
  busyTask.value = { ...busyTask.value, [j.id]: action }
  try {
    if (j.paused) await api.resumeTask(j.id)
    else await api.pauseTask(j.id)
    tasks.value = await api.tasks()
    if (health.value) health.value = await api.health()
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    const next = { ...busyTask.value }
    delete next[j.id]
    busyTask.value = next
  }
}

async function runTaskNow(j: Job) {
  error.value = ''
  viewingRunId.value = null
  busyTask.value = { ...busyTask.value, [j.id]: 'run' }
  try {
    result.value = await api.runTask(j.id)
    intent.value = result.value.intent
    await refreshMeta()
    await nextTick()
    document.querySelector('.card-result')?.scrollIntoView({ behavior: reduceMotion ? 'auto' : 'smooth', block: 'start' })
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    const next = { ...busyTask.value }
    delete next[j.id]
    busyTask.value = next
  }
}

async function deleteTask(id: string) {
  error.value = ''
  try {
    await api.removeTask(id)
    tasks.value = await api.tasks()
    if (health.value) health.value = await api.health()
  } catch (e) {
    error.value = (e as Error).message
  }
}

async function retryUndelivered() {
  if (isDemoMode.value || retryingDelivery.value) return
  error.value = ''
  deliveryMsg.value = ''
  retryingDelivery.value = true
  try {
    const res = await api.retryFingerprints()
    deliveryOk.value = res.failed.length === 0 && res.retried_items > 0
    deliveryMsg.value = res.message
    health.value = await api.health()
    files.value = await api.files()
  } catch (e) {
    deliveryOk.value = false
    deliveryMsg.value = (e as Error).message
  } finally {
    retryingDelivery.value = false
  }
}

// 不可恢复的操作用自己的确认框：原生 confirm 是浏览器另一套观感，也没法带上下文
function clearFingerprints() {
  confirmEl.value?.showModal()
}

async function confirmClearFingerprints() {
  confirmEl.value?.close()
  error.value = ''
  try {
    await api.clearFingerprints()
    if (health.value) health.value = await api.health()
  } catch (e) {
    error.value = (e as Error).message
  }
}

async function testPush() {
  error.value = ''
  pushMsg.value = ''
  loading.push = true
  try {
    const res = await api.testPush()
    pushOk.value = res.errors.length === 0
    const ok = res.sent.length ? `已发送：${res.sent.join('、')}` : '无渠道发送'
    pushMsg.value = res.errors.length ? `${ok}；失败：${res.errors.join('；')}` : ok
  } catch (e) {
    pushOk.value = false
    pushMsg.value = (e as Error).message
  } finally {
    loading.push = false
  }
}

// ---------------- 截止提醒预览与试发（S6） ----------------
const reminderPreview = ref<ReminderPreview | null>(null)
const reminderPreviewOpen = ref(false)
const reminderPreviewDate = ref('')
const reminderPreviewLoading = ref(false)
const reminderTestLoading = ref(false)
const reminderMsg = ref('')
const reminderOk = ref(false)

async function loadReminderPreview() {
  reminderPreviewLoading.value = true
  reminderMsg.value = ''
  try {
    reminderPreview.value = await api.reminderPreview(reminderPreviewDate.value || undefined)
    reminderPreviewOpen.value = true
  } catch (e) {
    reminderOk.value = false
    reminderMsg.value = (e as Error).message
  } finally {
    reminderPreviewLoading.value = false
  }
}

function toggleReminderPreview() {
  if (reminderPreviewOpen.value) {
    reminderPreviewOpen.value = false
    return
  }
  void loadReminderPreview()
}

async function sendReminderTest() {
  if (isDemoMode.value || reminderTestLoading.value) return
  reminderTestLoading.value = true
  reminderMsg.value = ''
  try {
    const res = await api.testReminder()
    reminderOk.value = res.errors.length === 0
    const ok = res.sent.length ? `测试提醒已发出（不占正式名额）：${res.sent.join('、')}` : ''
    reminderMsg.value = res.errors.length ? `${ok}；失败：${res.errors.join('；')}` : ok || '未找到已启用推送通道'
  } catch (e) {
    reminderOk.value = false
    reminderMsg.value = (e as Error).message
  } finally {
    reminderTestLoading.value = false
  }
}

function channelName(key: string): string {
  return key === 'email' ? '邮件' : '群机器人'
}

// ---------------- 订阅任务编辑与推送通道（S8 / S9） ----------------
const editDialogEl = ref<HTMLDialogElement | null>(null)
const editingJobId = ref<string | null>(null)
const editTargetPaused = ref(false)
const editSaving = ref(false)
const editError = ref('')
const editForm = reactive({ query: '', cron: '', push_channels: '' })

function pushModeShort(mode?: string): string {
  if (mode === 'all') return '推送：邮件+群'
  if (mode === 'email') return '推送：仅邮件'
  if (mode === 'webhook') return '推送：仅群'
  if (mode === 'none') return '只出文档'
  return ''
}

function openTaskEdit(j: Job) {
  editingJobId.value = j.id
  editForm.query = j.query
  editForm.cron = j.cron
  editForm.push_channels = j.push_channels || ''
  editTargetPaused.value = j.paused
  editError.value = ''
  editDialogEl.value?.showModal()
}

async function saveTaskEdit() {
  if (!editingJobId.value || editSaving.value) return
  editSaving.value = true
  editError.value = ''
  try {
    await api.updateTask(editingJobId.value, {
      query: editForm.query.trim(),
      cron: editForm.cron.trim(),
      push_channels: editForm.push_channels,
    })
    tasks.value = await api.tasks()
    if (health.value) health.value = await api.health()
    editDialogEl.value?.close()
    editingJobId.value = null
  } catch (e) {
    editError.value = (e as Error).message
  } finally {
    editSaving.value = false
  }
}

function fmtTime(v: string | number | null): string {
  if (v === null || v === undefined || v === '') return '—'
  const d = new Date(v)
  if (isNaN(d.getTime())) return String(v)
  return d.toLocaleString('zh-CN', { hour12: false })
}

function fmtSize(n: number): string {
  if (n < 1024) return n + ' B'
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB'
  return (n / 1048576).toFixed(1) + ' MB'
}

function docUrl(path: string | null): string {
  if (!path) return '#'
  const name = path.split('/').pop() || path
  return '/api/files/' + encodeURIComponent(name)
}
</script>

<template>
  <header class="topbar">
    <div class="topbar-inner">
      <div class="brand">
        <div class="logo" aria-hidden="true">标</div>
        <div>
          <h1>AI-Bid-Agent</h1>
          <p class="sub">招投标信息智能聚合 · 自然语言进，结构化 Word 出</p>
        </div>
      </div>
      <!-- 顶栏只留三个状态：后端 / 模型 / 推送；明细与操作收进下面的展开面板 -->
      <div class="topbar-right">
        <span class="dateline">{{ todayLabel }}</span>
        <!-- 标签本身可点：点一下展开明细与配置指引（黄色＝还没配，不是坏了） -->
        <span class="tag tag-click" :class="backendTag.cls" :title="backendTag.title" @click="settingsOpen = true">{{ backendTag.text }}</span>
        <span class="tag tag-click" :class="modelTag.cls" :title="modelTag.title + '（点击查看明细）'" @click="settingsOpen = true">{{ modelTag.text }}</span>
        <span class="tag tag-click" :class="pushTag.cls" :title="pushTag.title + '（点击查看明细）'" @click="settingsOpen = true">{{ pushTag.text }}</span>
        <button
          v-if="health"
          class="btn btn-sm"
          :aria-expanded="settingsOpen"
          @click="settingsOpen = !settingsOpen"
        >
          {{ settingsOpen ? '收起' : '更多状态' }}
        </button>
      </div>
    </div>
    <div class="settings" v-if="settingsOpen && health">
      <span class="stat" :title="siteSummaryTitle">站点 <b>{{ calibratedSites }}</b>/{{ health.sites.length }} 已校准</span>
      <span class="stat">指纹 <b>{{ health.fingerprints }}</b></span>
      <span class="stat">定时 <b>{{ health.scheduled_jobs }}</b></span>
      <span v-if="health.reminder?.enabled" class="stat" :title="`提前 ${health.reminder.days_before.join('/')} 天提醒`">截止提醒 <b>{{ fmtHM(health.reminder.hour, health.reminder.minute) }}</b></span>
      <span
        v-for="(c, i) in pushChannels"
        :key="c.name"
        class="tag"
        :class="[!c.on ? 'tag-muted' : c.ready ? 'tag-ok' : 'tag-warn', { lead: i === 0 }]"
      >{{ c.text }}</span>
      <button
        class="btn btn-sm lead"
        :disabled="loading.push || isDemoMode"
        :title="isDemoMode ? '演示模式不对外发送任何消息，自测不可用' : '向所有已启用通道各发一条测试消息'"
        @click="testPush"
      >
        {{ loading.push ? '发送中…' : '推送自测' }}
      </button>
      <button class="btn btn-sm" :disabled="reminderPreviewLoading" title="只读查看按当前规则会提醒的条目，不发送也不写提醒账本" @click="toggleReminderPreview">
        {{ reminderPreviewLoading ? '查询中…' : reminderPreviewOpen ? '收起提醒预览' : '截止提醒预览' }}
      </button>
      <button
        class="btn btn-sm"
        :disabled="isDemoMode || reminderTestLoading"
        :title="isDemoMode ? '演示模式已禁用写操作' : '发一条标明【测试】的提醒样例，不消耗正式提醒名额'"
        @click="sendReminderTest"
      >{{ reminderTestLoading ? '试发中…' : '提醒试发' }}</button>
      <button class="btn btn-sm" :disabled="loading.meta" @click="refreshMeta">刷新</button>
      <!-- 不可恢复的操作：离开品牌区，放在面板末尾，且走自己的确认框 -->
      <span class="spacer"></span>
      <button
        class="btn btn-sm btn-danger"
        :disabled="isDemoMode"
        :title="isDemoMode ? '演示沙箱每轮自动重置，无需手动清空' : '清空后，同一批公告会再次计为新增并重复推送，不可恢复'"
        @click="clearFingerprints"
      >清空指纹</button>
      <p v-if="pushMsg" class="settings-msg" :class="pushOk ? 'ok' : 'err'">{{ pushMsg }}</p>
      <p v-if="reminderMsg" class="settings-msg" :class="reminderOk ? 'ok' : 'err'">{{ reminderMsg }}</p>
      <div v-if="reminderPreviewOpen && reminderPreview" class="reminder-preview">
        <div class="reminder-preview-head">
          <span>预览日期</span>
          <input v-model="reminderPreviewDate" type="date" @change="loadReminderPreview" />
          <button class="btn btn-sm" :disabled="reminderPreviewLoading" @click="reminderPreviewDate = ''; loadReminderPreview()">回到今天</button>
          <span>
            {{ reminderPreview.date }}{{ reminderPreview.is_today ? '（今天尚未发出的）' : '（该日预计发出的）' }} · 共 <b>{{ reminderPreview.count }}</b> 条
          </span>
          <span class="muted-xs">
            每天 {{ String(reminderPreview.hour).padStart(2, '0') }}:{{ String(reminderPreview.minute).padStart(2, '0') }} · 档位 T-{{ reminderPreview.days_before.join('/T-') }}
          </span>
          <span v-for="ch in reminderPreview.channels" :key="ch.key" class="tag" :class="ch.enabled ? 'tag-ok' : 'tag-muted'">
            {{ ch.label }}{{ ch.enabled ? ` ${ch.count} 条` : '未启用' }}
          </span>
          <span v-if="!reminderPreview.enabled" class="tag tag-warn">提醒总开关已关闭，此处仅为模拟筛选</span>
        </div>
        <ul v-if="reminderPreview.items.length" class="reminder-preview-list">
          <li v-for="it in reminderPreview.items" :key="it.fingerprint">
            <div>
              <span class="tag" :class="it.days_left === 0 ? 'tag-warn' : 'tag-muted'" style="margin-right: 6px;">{{ it.label }}</span>
              <a :href="it.url" target="_blank">{{ it.title }}</a>
            </div>
            <span class="muted-xs">
              截止 {{ it.deadline }} · {{ it.source || '—' }}
              <template v-if="it.channels?.length"> · 将发往 {{ it.channels.map(channelName).join('、') }}</template>
            </span>
          </li>
        </ul>
        <p v-else class="empty-line" style="margin: 8px 0 0;">该日期按当前规则与去重记录，没有需要新发出的截止提醒（已发过或档位已送达的不会重复发）。</p>
      </div>
    </div>
  </header>

  <main class="page">
    <!-- 上一轮没跑成：失败/部分/跳过各自一句，让「没消息」不再等于「没事」 -->
    <div v-if="runAlert" class="run-alert" :class="runAlert.cls">
      <span class="run-alert-text">{{ runAlert.text }}</span>
      <span class="run-alert-detail">{{ runAlert.detail }}</span>
    </div>
    <!-- 近 72 小时有公告 Word 生成失败或部分通道未送达：手动补推，不清指纹、不重复骚扰已收到的人 -->
    <div v-if="(health?.pending_delivery?.items ?? 0) > 0 || deliveryMsg" class="run-alert run-alert-warn">
      <template v-if="(health?.pending_delivery?.items ?? 0) > 0">
        <span class="run-alert-text">有 {{ health?.pending_delivery?.items }} 条近 72 小时的公告尚未完成生成或推送</span>
        <div class="delivery-retry-actions">
          <button
            class="btn btn-sm"
            :disabled="retryingDelivery || isDemoMode"
            :title="isDemoMode ? '演示模式下仅可查看，不能触发补推' : '用已存正文重新生成 Word，只补发给尚未收到的启用通道'"
            @click="retryUndelivered"
          >
            {{ retryingDelivery ? '补推中…' : `补推未送达（${health?.pending_delivery?.items} 条）` }}
          </button>
          <span v-if="isDemoMode" class="delivery-retry-msg">演示模式下不可补推</span>
        </div>
      </template>
      <span v-if="deliveryMsg" class="delivery-retry-msg" :style="{ color: deliveryOk ? 'var(--ink-2)' : 'var(--warn)' }">{{ deliveryMsg }}</span>
    </div>
    <!-- 首跑引导：只在「有项没配」且用户没点过「知道了」时出现 -->
    <div v-if="setupVisible" class="setup">
      <div class="setup-head">
        <b>有 {{ setupHints.length }} 项还没配置——顶栏的黄色标签就是它，不是故障。</b>
        <span class="setup-sub">按下面几行填进对应文件，保存后重启服务即可，缺哪项填哪项。</span>
        <button class="btn btn-sm" @click="dismissSetup">知道了</button>
      </div>
      <ul class="setup-list">
        <li v-for="hint in setupHints" :key="hint">{{ hint }}</li>
      </ul>
    </div>

    <section class="card card-input">
      <p class="eyebrow">本期采集指令</p>
      <h2>一句话需求</h2>
      <textarea
        v-model="query"
        rows="2"
        placeholder="例如：最近3个月的合肥云平台采购"
      ></textarea>
      <div class="chips">
        <button v-for="ex in EXAMPLES" :key="ex" class="chip" @click="query = ex">{{ ex }}</button>
      </div>
      <div class="actions">
        <label class="opt" title="勾上：找完生成 Word 文档；不勾：只在页面上看结果">
          <input type="checkbox" v-model="writeDoc" />生成 Word</label>
        <label class="opt" title="勾上：你说「每天9点发我」这类话时会真的定时执行；不勾：只提示不注册">
          <input type="checkbox" v-model="schedule" />允许注册定时任务</label>
        <span class="spacer"></span>
        <button class="btn" :disabled="loading.parse" @click="doParse" title="只拆解这句话，不去找公告，秒回">
          <span v-if="loading.parse" class="spinner"></span>
          {{ loading.parse ? '解析中…' : '预览解析（不抓取）' }}
        </button>
        <button class="btn btn-primary" :disabled="loading.run" @click="doRun" title="按这句话去找公告，去重后汇总成 Word">
          <span v-if="loading.run" class="spinner spinner-light"></span>
          {{ loading.run ? '执行中…' : '执行全链路' }}
        </button>
      </div>
      <div class="pipe" :class="{ 'pipe-done': !!result && !loading.run }" aria-label="全链路流程">
        <div v-for="(step, i) in PIPE_STEPS" :key="step" class="pipe-step" :class="pipeState(i)">
          <span class="pipe-dot" aria-hidden="true"></span>
          <span class="pipe-label">{{ step }}</span>
        </div>
      </div>
      <p v-if="loading.run" class="pipe-live" data-testid="pipe-live">
        {{ liveStageText }}<template v-if="pipeProgress?.stage === 'fetch' && pipeProgress.sites_total">（{{ pipeProgress.sites_done }}/{{ pipeProgress.sites_total }} 个站点）</template> · 已耗时 {{ (pipeProgress?.elapsed_seconds ?? 0).toFixed(0) }}s
      </p>
      <p v-if="pipeNotice" class="pipe-notice" role="status" data-testid="pipe-notice">{{ pipeNotice }}</p>

      <details v-if="judgeEnabled" class="judge-preview-box">
        <summary><span class="chev" aria-hidden="true">▸</span>手上有公告？粘贴原文核对资格</summary>
        <p class="judge-preview-tip">粘贴公告正文（含资格要求部分），或直接粘贴已接入站点的公告链接；只核对资格，不会推送或改动已看过的公告。</p>
        <textarea
          v-model="previewInput"
          rows="4"
          placeholder="例如：投标人须具备电子与智能化工程专业承包二级及以上资质，且近三年具有同类项目业绩……"
        ></textarea>
        <div class="judge-preview-actions">
          <button class="btn btn-sm btn-primary" :disabled="previewLoading" @click="runJudgePreview">
            {{ previewLoading ? '核对中…' : '核对资格' }}
          </button>
          <span v-if="previewError" class="judge-preview-error" role="alert">{{ previewError }}</span>
        </div>
        <JudgeTable v-if="previewJudge" :judge="previewJudge" />
      </details>
    </section>

    <p v-if="error" ref="errorEl" class="error" role="alert">{{ error }}</p>

    <section class="panel">
      <h2>运行趋势</h2>
      <p class="muted-xs" style="margin: 2px 0 8px">近 14 天，每天跑了几轮、各自新增几条</p>
      <!-- 活跃日少于 3 天时折线是一条贴地的线：改一句话摘要，不画空图 -->
      <div v-if="trendActiveDays >= 3" ref="trendEl" class="chart chart-trend"></div>
      <p v-else class="chart-note">
        <span v-if="trendTotals.runs">
          近 14 天运行 <b>{{ trendTotals.runs }}</b> 轮、新增 <b>{{ trendTotals.fresh }}</b> 条。再跑几天，这里会长出趋势图。
        </span>
        <span v-else>近 14 天还没有运行记录。跑一轮，这里就开始记录。</span>
      </p>
    </section>

    <div class="duo" :class="{ 'duo-both': intent && result }">
      <section class="side" v-if="intent">
        <h2>意图解析</h2>
        <dl class="kv">
          <div><dt>关键词</dt><dd class="kw">{{ intent.keyword || '—' }}</dd></div>
          <div><dt>区域</dt><dd>{{ intent.region || '不限' }}</dd></div>
          <div>
            <dt>时间范围</dt>
            <dd>{{ intent.time_range_text || '—' }}<br /><span class="muted-xs">{{ intent.start_date }} ~ {{ intent.end_date }}</span></dd>
          </div>
          <div>
            <dt>定时</dt>
            <dd>
              <template v-if="intent.cron">
                {{ intent.frequency_text }}<br /><code>{{ intent.cron }}</code>
              </template>
              <span v-else class="muted-xs">未要求定时</span>
            </dd>
          </div>
          <div><dt>理解方式</dt><dd><span class="tag tag-muted">{{ parserLabel(intent.parser) }}</span></dd></div>
          <div v-if="intent.stage_filter?.length">
            <dt>阶段偏好</dt>
            <dd>
              <span v-for="s in intent.stage_filter" :key="s" class="tag tag-ok" style="margin-right: 4px">{{ s }}</span>
              <span class="muted-xs">只看这些阶段</span>
            </dd>
          </div>
          <div v-if="intent.exclude_keywords?.length">
            <dt>排除词</dt>
            <dd>标题含「{{ intent.exclude_keywords.join('、') }}」的不展示<span v-if="result?.filtered" class="muted-xs">（本轮筛除 {{ result.filtered }} 条）</span></dd>
          </div>
          <div>
            <dt>指定站点</dt>
            <dd>{{ intent.sites.length ? intent.sites.join('、') : '全部启用站点' }}</dd>
          </div>
        </dl>
      </section>

      <section class="card card-result" v-if="result">
        <div class="result-head">
          <h2>{{ viewingRunId ? `历史结果 #${viewingRunId}` : '执行结果' }}</h2>
          <span class="seal-stamp" :class="{ archived: !!viewingRunId }" aria-hidden="true">{{ viewingRunId ? '存档' : '成稿' }}</span>
        </div>
        <p v-if="viewingRunId" class="note">
          正在回看历史快照；结果卡、字段与文档链接都来自那一轮，不会重新抓取。
        </p>
        <div class="kpis">
          <div class="kpi kpi-good"><b>{{ kpi.fresh }}</b><span>新公告</span></div>
          <div class="kpi" :title="`共 ${result.items.length} 条公告；同一项目的招标、更正、中标并成一组`"><b>{{ kpi.groups }}</b><span>项目</span></div>
          <div class="kpi" title="最新一条公告仍处于招标（采购）阶段、还能参与的项目数"><b>{{ kpi.openTenders }}</b><span>招标中</span></div>
          <div class="kpi" title="有效投标截止在今天到 7 天内的项目数"><b>{{ dueSoonCount }}</b><span>7 天内截止</span></div>
          <div class="kpi kpi-accent" :class="{ 'kpi-urgent': earliestDeadline?.urgent }" title="全部项目里还没过期、最近的那个投标截止">
            <b>{{ earliestDeadline ? earliestDeadline.date : '—' }}</b><span>最近截止{{ earliestDeadline?.time ? ` ${earliestDeadline.time}` : '' }}</span>
          </div>
        </div>
        <p v-if="deadlineChangedCount" class="note">
          有 {{ deadlineChangedCount }} 个项目的截止时间发生过变更——以组内最新一条公告为准。
        </p>
        <p v-if="result.query_stats && result.query_stats.query_total" class="note query-stats-note">
          这个条件累计找到过 {{ result.query_stats.query_total }} 条公告，本轮 {{ result.query_stats.matched_now }} 条。
        </p>
        <p v-if="result.judge_stats && result.judge_stats.clauses > 0" class="note judge-stats-note">
          本轮新公告资格核对：{{ result.judge_stats.notices }} 条公告共 {{ result.judge_stats.clauses }} 条要求
          （<span class="judge-c-pass">规则明确符合 {{ result.judge_stats.pass }}</span> ·
          <span class="judge-c-likely">倾向符合 {{ result.judge_stats.likely }}</span> ·
          <span class="judge-c-risk">风险或待核实 {{ result.judge_stats.risk }}</span>）
          <span class="tag tag-muted">规则初筛</span>
        </p>

        <div class="charts" v-if="result.items.length" :class="{ 'charts-single': ringDegraded || sourceDegraded }">
          <!-- 只有一类时环图是个整圆：换成一行数字；只有一个来源时横条图同样退化成一句话 -->
          <div class="chart-box" v-if="!ringDegraded">
            <h3>新增占比</h3>
            <div ref="donutEl" class="chart"></div>
          </div>
          <div class="chart-note" v-else>
            <div><b>{{ freshCount }}</b> 新公告 · <b>{{ dupCount }}</b> 已看过</div>
          </div>
          <div class="chart-box" v-if="!sourceDegraded">
            <h3>来源站点分布</h3>
            <div ref="barEl" class="chart"></div>
          </div>
          <div class="chart-note" v-else>
            <div>公告全部来自 <b>{{ sourceLine }}</b></div>
          </div>
        </div>

        <div v-if="result.summary" class="summary-box">
          <div class="summary-head">
            <h3>重点速览</h3>
            <span class="tag" :class="summaryIsRule ? 'tag-muted' : 'tag-ok'">
              {{ summaryIsRule ? '规则整理' : 'AI 摘要' }}
            </span>
          </div>
          <p v-if="result.summary.overview" class="summary-overview">{{ result.summary.overview }}</p>
          <ol class="summary-picks">
            <li v-for="p in result.summary.picks" :key="p.index">
              <a :href="p.url" target="_blank" rel="noopener">{{ p.title }}</a>
              <p v-if="summaryIsRule" class="summary-fields"><span>关键字段</span>{{ p.fields_brief || '—' }}</p>
              <p v-else class="summary-why"><span>为什么值得看</span>{{ p.why }}</p>
              <p v-if="!summaryIsRule" class="summary-risk"><span>风险提示</span>{{ p.risk }}</p>
            </li>
          </ol>
          <p v-if="result.summary.truncated" class="summary-note">
            条目较多，仅分析前 {{ result.summary.items_considered }} 条（共 {{ result.summary.items_total }} 条）。
          </p>
        </div>

        <p v-if="result.scheduled_job" class="note">
          已注册定时任务 <code>{{ result.scheduled_job }}</code>（可在下方任务表删除）
        </p>
        <p v-if="result.doc_path" class="note">
          <template v-if="result.doc_exists === false">
            当时的 Word 文件已被清理或换了机器，不在产物目录里
            <button
              class="btn btn-sm"
              :disabled="loading.export || viewingRunId == null || isDemoMode"
              :title="isDemoMode ? '演示模式下不可重新导出' : viewingRunId == null ? '只有历史回看才需要重新导出' : '照本轮快照重新生成一份 Word，不抓站、不推送'"
              @click="reexportDoc(viewingRunId)"
            >{{ loading.export ? '导出中…' : '重新导出' }}</button>
          </template>
          <template v-else>
            Word 已生成
            <a class="btn btn-sm" :href="docUrl(result.doc_path)" target="_blank" :title="result.doc_path">下载 Word</a>
          </template>
        </p>
        <p v-if="pushedLabel" class="note">已推送到 {{ pushedLabel }}（邮件带 Word 附件，群消息是标题速览）</p>
        <ul v-if="visibleNotes.length" class="notes">
          <li v-for="n in visibleNotes" :key="n">{{ n }}</li>
        </ul>
        <!-- 三档各一种颜色：红＝这一轮的结论不完整；橙＝功能降级但结果可用；灰＝中性说明 -->
        <ul v-if="result.failures?.length" class="failures">
          <li v-for="f in result.failures" :key="f">{{ f }}</li>
        </ul>
        <ul v-if="result.warnings.length" class="warnings">
          <li v-for="w in result.warnings" :key="w">{{ w }}</li>
        </ul>

        <div v-if="resultGroups.length" class="result-filters" aria-label="结果筛选与排序">
          <div class="filter-chips">
            <button
              type="button"
              class="filter-chip-btn"
              :class="{ active: filterOpenOnly }"
              :aria-pressed="filterOpenOnly"
              title="组内最新公告为招标/采购阶段（已出中标或更正结果的不算）"
              @click="filterOpenOnly = !filterOpenOnly; tableExpanded = false"
            >
              仅招标中
            </button>
            <button
              type="button"
              class="filter-chip-btn"
              :class="{ active: filterHasBudget }"
              :aria-pressed="filterHasBudget"
              title="组内至少一条公告提取到预算金额"
              @click="filterHasBudget = !filterHasBudget; tableExpanded = false"
            >
              有预算
            </button>
            <button
              type="button"
              class="filter-chip-btn"
              :class="{ active: filterDueIn7 }"
              :aria-pressed="filterDueIn7"
              title="有效投标截止在未来 7 天内（含今天，不含已截止及已出结果项目）"
              @click="filterDueIn7 = !filterDueIn7; tableExpanded = false"
            >
              7 天内截止
            </button>
          </div>
          <label class="filter-sort">
            <span class="muted-xs">排序</span>
            <select v-model="groupSortMode" class="filter-sort-select" aria-label="项目排序方式">
              <option value="default">默认（最新日期）</option>
              <option value="deadline_asc">截止时间升序</option>
              <option value="budget_desc">预算从高到低</option>
              <option value="budget_asc">预算从低到高</option>
            </select>
          </label>
          <span v-if="hasActiveResultFilter" class="filter-count" data-testid="filter-count">
            筛选显示 {{ filteredGroups.length }}/{{ resultGroups.length }}
          </span>
          <button
            v-if="hasActiveResultFilter"
            type="button"
            class="btn btn-sm filter-reset"
            data-testid="filter-reset"
            @click="resetResultFilters"
          >
            清空筛选
          </button>
        </div>
        <p v-if="hasActiveResultFilter" class="note filter-kpi-note" data-testid="filter-kpi-note">
          筛选显示 {{ filteredGroups.length }}/{{ resultGroups.length }} 个项目；上方 KPI 与「共 {{ result.items.length }} 条」仍为本轮整体口径，原始结果未改动。
        </p>

        <table v-if="filteredGroups.length" data-testid="result-table">
          <thead>
            <tr><th>项目 / 标题</th><th class="col-src">来源</th><th class="col-date">最新日期</th><th class="col-state">状态</th></tr>
          </thead>
          <tbody>
            <tr v-for="(g, idx) in visibleGroups" :key="g.key" :data-group-key="g.key" :style="{ '--i': idx }">
              <td>
                <a :href="g.stages[0]?.url" target="_blank" rel="noopener">{{ g.title }}</a>
                <template v-if="groupDeadline(g)">
                  <span
                    class="deadline-chip"
                    :class="{ urgent: groupDeadline(g)?.urgent, expired: groupDeadline(g)?.expired }"
                    :title="`投标截止 ${g.stages.map((s) => s.fields?.deadline).find(Boolean) || ''}`"
                  >
                    {{ groupDeadline(g)?.expired ? '已截止 ' : '截止 ' }}{{ groupDeadline(g)?.text }}
                  </span>
                </template>
                <template v-if="g.count > 1">
                  <span class="tag tag-muted group-count">同项目 {{ g.count }} 条</span>
                  <span v-if="g.extended" class="tag tag-warn group-extended" title="组内截止时间往后推迟或公告标题含延期/顺延">延期</span>
                  <p
                    v-if="g.earliest_tender_date || g.latest_clarify_date"
                    class="timeline-summary"
                    :title="(g.timeline || []).map((t) => `${t.date} ${t.stage}`).join(' → ')"
                  >
                    <template v-if="g.earliest_tender_date">最早招标 {{ g.earliest_tender_date }}</template>
                    <template v-if="g.earliest_tender_date && g.latest_clarify_date"> · </template>
                    <template v-if="g.latest_clarify_date">最新更正 {{ g.latest_clarify_date }}</template>
                  </p>
                  <div class="stage-chips">
                    <a
                      v-for="s in g.stages"
                      :key="s.fingerprint"
                      class="stage-chip"
                      :class="{ 'is-new': s.is_new }"
                      :href="s.url"
                      target="_blank"
                      rel="noopener"
                      :title="`${s.title}（${s.date || '日期未知'}）${s.deadline && s.deadline !== (s.fields?.deadline || '') ? '，截止 ' + s.deadline : ''}`"
                    >
                      <span class="stage-name">{{ s.stage }}</span>
                      <span class="stage-date">{{ s.date ? s.date.slice(5) : '—' }}</span>
                      <span v-if="s.deadline_changed" class="stage-change-flag" title="该公告投标截止与更早一条公告不同">截止变更</span>
                    </a>
                  </div>
                  <details>
                    <summary><span class="chev" aria-hidden="true">▸</span>展开逐条摘要</summary>
                    <div v-for="s in g.stages" :key="s.fingerprint" class="stage-detail">
                      <p class="stage-detail-head">
                        <b>{{ s.stage }}</b>
                        <span v-if="s.deadline_changed" class="tag tag-warn stage-detail-change">截止变更</span>
                        · {{ s.date || '—' }} · {{ shortSource(s.source_name) }} · {{ s.title }}
                      </p>
                      <p v-if="fieldEntries(s.fields).length || missingFieldText(s.fields)" class="field-chips">
                        <span v-for="f in fieldEntries(s.fields)" :key="f.key" class="field-chip">
                          <i>{{ f.label }}</i>{{ f.value }}
                        </span>
                        <span v-if="missingFieldText(s.fields)" class="field-chip is-empty">{{ missingFieldText(s.fields) }}</span>
                      </p>
                      <p v-if="s.judge && s.judge.total" class="stage-judge-entry">
                        <button type="button" class="btn btn-sm" @click="openJudgeEntry(s.fingerprint)">查看本条资格核对（{{ s.judge.total }} 条）→</button>
                      </p>
                      <p class="content">{{ s.content }}</p>
                    </div>
                  </details>
                </template>
                <details v-else>
                  <summary><span class="chev" aria-hidden="true">▸</span>展开摘要</summary>
                  <p v-if="fieldEntries(g.stages[0]?.fields).length || missingFieldText(g.stages[0]?.fields)" class="field-chips">
                    <span v-for="f in fieldEntries(g.stages[0]?.fields)" :key="f.key" class="field-chip">
                      <i>{{ f.label }}</i>{{ f.value }}
                    </span>
                    <span v-if="missingFieldText(g.stages[0]?.fields)" class="field-chip is-empty">{{ missingFieldText(g.stages[0]?.fields) }}</span>
                  </p>
                  <p v-if="g.stages[0]?.judge && g.stages[0]?.judge?.total" class="stage-judge-entry">
                    <button type="button" class="btn btn-sm" @click="openJudgeEntry(g.stages[0].fingerprint)">查看本条资格核对（{{ g.stages[0].judge.total }} 条）→</button>
                  </p>
                  <p class="content">{{ g.stages[0]?.content }}</p>
                </details>
              </td>
              <td class="col-src" data-label="来源" :title="g.sources.join('、')">{{ g.sources.map(shortSource).join(' / ') }}</td>
              <td class="col-date" data-label="日期">{{ g.latest_date || '—' }}</td>
              <td class="col-state" data-label="状态">
                <span class="tag" :class="g.has_new ? 'tag-ok' : 'tag-muted'">{{ g.has_new ? '新增' : '重复' }}</span>
              </td>
            </tr>
          </tbody>
        </table>
        <div v-else-if="result.items.length" class="empty">
          <b>没有符合当前筛选条件的项目</b>
          <span>本轮共 {{ resultGroups.length }} 个项目（{{ result.items.length }} 条），当前筛选把它们都过滤掉了。</span>
          <button type="button" class="btn btn-sm" style="margin-top: 10px" @click="resetResultFilters">清空筛选与排序</button>
        </div>
        <div v-else class="empty">
          <svg viewBox="0 0 48 48" width="40" height="40" aria-hidden="true">
            <circle cx="24" cy="24" r="20" fill="none" stroke="currentColor" stroke-width="2.5" stroke-dasharray="4 6" />
            <path d="M17 24l5 5 10-11" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <b>没有新公告</b>
          <span>之前给过你的公告不会重复推送；站点上新发布的内容，下次会带给你。</span>
        </div>
        <p v-if="filteredGroups.length > TABLE_PAGE" class="more">
          <button class="btn btn-sm" @click="tableExpanded = !tableExpanded">
            {{ tableExpanded ? '收起' : `展开全部 ${filteredGroups.length} 个项目` }}
          </button>
          <span class="muted-xs" v-if="!tableExpanded">当前显示前 {{ TABLE_PAGE }} 个项目（筛选后共 {{ filteredGroups.length }} 个项目）</span>
        </p>

        <section v-if="activeJudgeEntry" ref="judgePanelEl" class="judge-panel" aria-label="资格核对">
          <div class="judge-panel-head">
            <h3>资格核对</h3>
            <span class="tag tag-muted">规则初筛</span>
            <span class="judge-panel-current">{{ activeJudgeEntry.label }}</span>
          </div>
          <div v-if="judgeEntries.length > 1" class="judge-switcher">
            <button
              v-for="e in judgeEntries"
              :key="e.key"
              type="button"
              class="chip judge-switch-chip"
              :class="{ active: activeJudgeEntry.key === e.key }"
              :title="e.label"
              @click="activeJudgeFp = e.key"
            >{{ e.sub }} · {{ e.judge.total }} 条</button>
          </div>
          <JudgeTable :judge="activeJudgeEntry.judge" />
        </section>
      </section>
    </div>

    <section class="panel panel-recent">
      <div class="panel-head">
        <h2>最近运行</h2>
        <span class="muted-xs">点「回看」打开那一轮的完整结果</span>
      </div>
      <div class="recent-tools">
        <input
          v-model="recentQ"
          class="recent-search"
          type="search"
          placeholder="搜原话 / 关键词 / 区域，如 充电桩"
          aria-label="搜索历史运行"
        />
        <select v-model="recentStatus" class="filter-sort-select" aria-label="按运行状态过滤">
          <option value="">全部状态</option>
          <option value="ok">成功</option>
          <option value="partial">部分站点失败</option>
          <option value="failed">失败</option>
          <option value="skipped">让路跳过</option>
        </select>
        <span class="muted-xs" data-testid="recent-total">
          共 {{ recentTotal }} 条<template v-if="recentTotal">
            · 第 {{ Math.floor(recentOffset / RECENT_PAGE) + 1 }}/{{ Math.ceil(recentTotal / RECENT_PAGE) }} 页</template
          >
        </span>
      </div>
      <table v-if="recentRuns.length">
        <thead>
          <tr><th>时间</th><th>查询原话</th><th class="col-state">状态</th><th class="col-date">新增</th><th></th></tr>
        </thead>
        <tbody>
          <tr v-for="r in recentRuns" :key="r.id">
            <td class="nowrap" data-label="时间">{{ fmtTime(r.ts) }}</td>
            <td class="wrap recent-query">{{ r.query }}</td>
            <td class="col-state" data-label="状态">
              <span class="tag" :class="statusClass(r.status)" :title="r.error || ''">{{ statusLabel(r.status) }}</span>
            </td>
            <td class="col-date" data-label="新增">{{ r.fresh }}</td>
            <td class="nowrap" data-label="">
              <button
                v-if="r.has_result"
                class="btn btn-sm"
                :disabled="loading.replay"
                @click="replayRun(r.id)"
              >{{ viewingRunId === r.id ? '当前查看' : '回看' }}</button>
              <span v-else class="muted-xs" :title="r.error || '这一轮没有生成可回看的结果'">无快照</span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else-if="recentQ || recentStatus" class="empty-line">
        没有匹配的运行记录 · 换个关键词或状态再试
      </p>
      <p v-else class="empty-line">还没有运行记录 · 跑一轮全链路或等定时任务触发后会出现在这里</p>
      <div v-if="recentTotal > RECENT_PAGE" class="recent-pager">
        <button
          class="btn btn-sm"
          :disabled="recentOffset === 0"
          @click="loadRecent(Math.max(0, recentOffset - RECENT_PAGE))"
        >上一页</button>
        <button
          class="btn btn-sm"
          :disabled="recentOffset + RECENT_PAGE >= recentTotal"
          @click="loadRecent(recentOffset + RECENT_PAGE)"
        >下一页</button>
      </div>
    </section>

    <section class="panel panel-tasks">
      <h2>定时任务</h2>
      <table v-if="tasks.length">
        <thead>
          <tr><th>查询原话 / 频率</th><th>下次执行</th><th>上次运行</th><th></th></tr>
        </thead>
        <tbody>
          <tr v-for="j in tasks" :key="j.id" :class="{ 'task-paused': j.paused }">
            <td class="wrap task-query">
              {{ j.query }}
              <br /><code class="task-cron">{{ j.cron }}</code>
              <span v-if="j.paused" class="tag tag-warn task-flag">已暂停</span>
              <span v-if="j.push_channels && pushModeShort(j.push_channels)" class="tag tag-muted task-flag">{{ pushModeShort(j.push_channels) }}</span>
            </td>
            <td data-label="下次执行">{{ j.paused ? '已暂停' : fmtTime(j.next_run) }}</td>
            <td data-label="上次运行">
              <div v-if="j.missed_scheduled_at && !j.paused" style="margin-bottom: 4px;">
                <span
                  class="tag tag-warn missed-badge"
                  style="margin-top: 0;"
                  :title="`计划触发时间 ${fmtTime(j.missed_scheduled_at)}，该时段程序未运行且无执行记录。点击右侧「立即执行」可手动补跑。`"
                >今日计划错过（停机）</span>
              </div>
              <template v-if="j.last_run">
                <span class="tag" :class="statusClass(j.last_run.status)" :title="j.last_run.error || ''">{{ statusLabel(j.last_run.status) }}</span>
                <span class="muted-xs task-last">新增 {{ j.last_run.fresh }} 条 · {{ fmtTime(j.last_run.ts) }}</span>
              </template>
              <span v-else class="muted-xs">还没跑过</span>
            </td>
            <td class="nowrap" data-label="">
              <span class="task-actions">
                <button class="btn btn-sm" :disabled="!!busyTask[j.id] || loading.run || isDemoMode" :title="isDemoMode ? '演示模式下不可立即执行任务' : '立即按该订阅设置跑一轮'" @click="runTaskNow(j)">
                  {{ busyTask[j.id] === 'run' ? '执行中…' : '立即执行' }}
                </button>
                <button class="btn btn-sm" :disabled="!!busyTask[j.id]" @click="toggleTask(j)">
                  {{ busyTask[j.id] === 'pause' ? '暂停中…' : busyTask[j.id] === 'resume' ? '恢复中…' : j.paused ? '恢复' : '暂停' }}
                </button>
                <button class="btn btn-sm" :disabled="!!busyTask[j.id]" @click="openTaskEdit(j)">编辑</button>
                <button class="btn btn-danger btn-sm" :disabled="!!busyTask[j.id]" @click="deleteTask(j.id)">删除</button>
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      <p v-else class="empty-line">暂无定时任务 · 原话里带上「每天9:00」这类频率就会自动注册</p>
    </section>

    <section class="panel">
      <h2>已生成文档</h2>
      <table v-if="files.length">
        <thead>
          <tr><th>文件名</th><th>大小</th><th>生成时间</th><th></th></tr>
        </thead>
        <tbody>
          <tr v-for="f in files" :key="f.name">
            <td class="wrap">{{ f.name }}</td>
            <td>{{ fmtSize(f.size) }}</td>
            <td>{{ fmtTime(f.modified * 1000) }}</td>
            <td><a class="btn btn-sm" :href="f.url" target="_blank">下载</a></td>
          </tr>
        </tbody>
      </table>
      <p v-else class="empty-line">还没有文档 · 勾着「生成 Word」执行一次全链路就有了</p>
    </section>

    <footer class="foot">AI-Bid-Agent · 一句话进，结构化 Word 出</footer>
  </main>

  <dialog ref="confirmEl" class="confirm" aria-labelledby="confirm-title">
    <h3 id="confirm-title">清空指纹库？</h3>
    <p>清空后，同一批公告会再次计为「新增」，重复生成文档、重复推送。指纹库没有备份，此操作不可恢复。</p>
    <div class="confirm-actions">
      <button class="btn" @click="confirmEl?.close()">取消</button>
      <button class="btn btn-danger-solid" @click="confirmClearFingerprints">确认清空</button>
    </div>
  </dialog>

  <dialog ref="editDialogEl" class="confirm task-edit" aria-labelledby="task-edit-title">
    <h3 id="task-edit-title">编辑订阅任务</h3>
    <p>保存只修改任务设置，不会立即触发抓取，也不会重新注册新任务；下次执行按新频率计算。</p>
    <div class="edit-field">
      <span>查询原话</span>
      <input v-model="editForm.query" type="text" maxlength="200" />
    </div>
    <div class="edit-field">
      <span>执行频率（cron：分 时 日 月 周，周日为 0）</span>
      <input v-model="editForm.cron" class="mono" type="text" placeholder="0 9 * * *" />
      <div class="cron-presets">
        <button type="button" class="btn btn-sm" @click="editForm.cron = '0 9 * * *'">每天 9:00</button>
        <button type="button" class="btn btn-sm" @click="editForm.cron = '30 8 * * *'">每天 8:30</button>
        <button type="button" class="btn btn-sm" @click="editForm.cron = '0 9 * * mon-fri'">工作日 9:00</button>
        <button type="button" class="btn btn-sm" @click="editForm.cron = '0 9 * * 1'">每周一 9:00</button>
      </div>
    </div>
    <div class="edit-field">
      <span>推送通道（只控制发给谁，不改变全局去重）</span>
      <select v-model="editForm.push_channels">
        <option value="">默认（跟随全局推送设置）</option>
        <option value="all">邮件+群</option>
        <option value="email">仅邮件</option>
        <option value="webhook">仅群机器人</option>
        <option value="none">只出文档不推送</option>
      </select>
    </div>
    <p v-if="editTargetPaused" class="edit-hint">当前任务处于暂停状态，保存后仍将保持暂停（需要时点「恢复」才会按计划运行）。</p>
    <p v-if="editError" class="settings-msg err">{{ editError }}</p>
    <div class="confirm-actions">
      <button class="btn" :disabled="editSaving" @click="editDialogEl?.close()">取消</button>
      <button class="btn btn-primary" :disabled="editSaving" @click="saveTaskEdit">{{ editSaving ? '保存中…' : '保存修改' }}</button>
    </div>
  </dialog>
</template>
