/** 薄 API 层：统一解包 {success, message, data}，非 2xx 或 success=false 一律抛错。 */

import type {
  FileItem,
  Health,
  HistoryDaily,
  HistoryPage,
  Job,
  JudgeResult,
  ParsedIntent,
  PipelineProgress,
  PipelineResult,
  ReminderPreview,
} from './types'

/** 推送测试返回结构：多渠道聚合，sent/errors 各自成列 */
export interface PushTestResult {
  sent: string[]
  errors: string[]
}

/** 手动补推近 72 小时未完整送达公告的结果（D5） */
export interface RetryDeliveryResult {
  retried_items: number
  sent_to: string[]
  failed: string[]
  doc_path: string | null
  remaining_items: number
  message: string
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init)
  let body: { success?: boolean; message?: string; data?: T } | null = null
  try {
    body = await resp.json()
  } catch {
    // 非 JSON 响应（如网关错误页），落到下面的统一报错
  }
  if (!resp.ok || !body?.success) {
    const err = new Error(body?.message || `请求失败（HTTP ${resp.status}）`) as Error & { status?: number }
    err.status = resp.status
    throw err
  }
  return body.data as T
}

function post<T>(url: string, payload: unknown): Promise<T> {
  return request<T>(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export const api = {
  health: () => request<Health>('/api/health'),

  parse: (query: string) => post<ParsedIntent>('/api/intent/parse', { query }),

  judgePreview: (payload: { text?: string; url?: string }) =>
    post<{ judge: JudgeResult; source: string; url: string | null; chars: number }>(
      '/api/judge/preview',
      payload,
    ),

  run: (query: string, writeDoc: boolean, schedule: boolean) =>
    post<PipelineResult>('/api/pipeline/run', { query, write_doc: writeDoc, schedule }),

  /** E1：流程轨道真实进度（进程内只读快照，仅在全链路请求进行中轮询） */
  pipelineProgress: () => request<PipelineProgress>('/api/pipeline/progress'),

  tasks: () => request<Job[]>('/api/tasks'),

  removeTask: (id: string) => request<null>(`/api/tasks/${encodeURIComponent(id)}`, { method: 'DELETE' }),

  pauseTask: (id: string) => post<Job>(`/api/tasks/${encodeURIComponent(id)}/pause`, {}),

  resumeTask: (id: string) => post<Job>(`/api/tasks/${encodeURIComponent(id)}/resume`, {}),

  runTask: (id: string) => post<PipelineResult>(`/api/tasks/${encodeURIComponent(id)}/run`, {}),

  updateTask: (id: string, payload: { query?: string; cron?: string; push_channels?: string }) =>
    request<Job>(`/api/tasks/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  reminderPreview: (date?: string) =>
    request<ReminderPreview>(`/api/reminders/preview${date ? `?date=${encodeURIComponent(date)}` : ''}`),

  testReminder: () => post<{ sent: string[]; errors: string[] }>('/api/reminders/test', {}),

  /** S10：最近运行一页，支持搜索原话/关键词、按状态过滤、翻页 */
  historyRecent: (params: { limit?: number; offset?: number; q?: string; status?: string } = {}) => {
    const search = new URLSearchParams()
    search.set('limit', String(params.limit ?? 12))
    if (params.offset) search.set('offset', String(params.offset))
    if (params.q?.trim()) search.set('q', params.q.trim())
    if (params.status) search.set('status', params.status)
    return request<HistoryPage>(`/api/history/recent?${search.toString()}`)
  },

  historyResult: (id: number) => request<PipelineResult>(`/api/history/recent/${id}`),

  /** S10：照快照重新导出一份 Word（不抓站、不改指纹、不推送） */
  exportHistory: (id: number) => post<{ doc_path: string }>(`/api/history/recent/${id}/export`, {}),

  files: () => request<FileItem[]>('/api/files'),

  clearFingerprints: () => post<{ removed: number }>('/api/fingerprints/clear', {}),

  retryFingerprints: () => post<RetryDeliveryResult>('/api/fingerprints/retry', {}),

  testPush: () => post<PushTestResult>('/api/push/test', {}),

  historyDaily: () => request<HistoryDaily[]>('/api/history/daily?days=14'),
}
