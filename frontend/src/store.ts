import { reasonText } from './ruleReasons'
import { defaultOverviewModules } from './overviewPreferences'
import { reactive, ref } from 'vue'
import { clearReadCache, invalidateReadCache } from './readCache'
import { clearNotificationCounts, invalidateNotificationCounts } from './notificationCounts'
import type { TelegramPreviewMessage, NotificationPreviewOptions } from './notificationPreview'
import type { Task, Sample } from './model'
import { emptyTask } from './model'
import { createWebsite, websiteDefinition } from './websites'
import type { EngineId } from './collectors'
import type { InstalledWebsite } from './websites'
import type { HotlistSettingsInput } from './hotlistSettings'
import type { ConnectionCheck, WorkspaceState, Target } from './shared'
import { channelMeta, clone, newTarget } from './shared'
export * from './shared'
const empty = (): WorkspaceState => ({
  tasks: [],
  targets: [],
  websites: [],
  collectors: [],
  settings: {
    workspaceName: '个人工作空间',
    workspaceDescription: 'Administrator',
    timezone: 'Asia/Shanghai',
    overviewModules: defaultOverviewModules(),
  },
})
export const state = reactive<WorkspaceState>(empty())
export const account = reactive({ username: '', created: false })
export const runtime = reactive<{ active: boolean; status: string; code: string | null }>({
  active: false,
  status: 'starting',
  code: null,
})
export const signedIn = ref(false)
export const toast = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
export function notify(message: string) {
  toast.value = message
  clearTimeout(timer)
  timer = setTimeout(() => (toast.value = ''), 6000)
}
let csrf = ''
export async function request<T = any>(
  path: string,
  method = 'GET',
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const response = await sendRequest(
    path,
    method,
    body === undefined ? undefined : JSON.stringify(body),
    'application/json',
    signal,
  )
  return response.json()
}
export async function sendRequest(
  path: string,
  method: string,
  body?: BodyInit,
  contentType = 'application/octet-stream',
  signal?: AbortSignal,
): Promise<Response> {
  const response = await fetch('/api/' + path, {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    signal,
    headers: {
      ...(body === undefined ? {} : { 'Content-Type': contentType }),
      ...(method === 'GET' ? {} : { 'X-CSRF-Token': csrf }),
    },
    ...(body === undefined ? {} : { body }),
  })
  if (!response.ok) {
    const data = await response.json().catch(() => ({ detail: '服务响应无效，请稍后重试。' }))
    if (
      response.status === 401 &&
      (path.startsWith('manage/') ||
        path === 'auth/administrator' ||
        path === 'auth/logout' ||
        path.startsWith('auth/sessions'))
    ) {
      clearReadCache()
      clearNotificationCounts()
      signedIn.value = false
      Object.assign(state, empty())
      window.dispatchEvent(new Event('seekbell-session-expired'))
    }
    // The status lets a form tell a version conflict or engine-in-use from an ordinary failure.
    throw Object.assign(
      new Error(typeof data.detail === 'string' ? data.detail : '操作失败，请检查配置后重试。'),
      {
        status: response.status,
        code: typeof data.code === 'string' ? data.code : undefined,
        references: Array.isArray(data.references) ? data.references : undefined,
      },
    )
  }
  const readOnlyTrial =
    path === 'manage/rules/evaluate' ||
    path === 'manage/rules/history' ||
    (path.startsWith('manage/history/posts/') && path.endsWith('/current-rule-trial'))
  if (
    method !== 'GET' &&
    path !== 'auth/logout' &&
    path !== 'manage/hotlists/selection' &&
    !readOnlyTrial
  ) {
    invalidateReadCache()
    invalidateNotificationCounts()
  }
  return response
}
function applyAuth(info: any) {
  account.created = info.initialized
  account.username = info.username || ''
  signedIn.value = info.authenticated
  csrf = info.csrf
}
export async function initialize() {
  applyAuth(await request('auth/status'))
  if (signedIn.value) await refresh()
}
export async function authenticate(
  setup: boolean,
  username: string,
  password: string,
  remember = false,
) {
  applyAuth(await request('auth/status'))
  if (signedIn.value) {
    await refresh()
    return
  }
  const info = await request(setup ? 'auth/setup' : 'auth/login', 'POST', {
    username,
    password,
    ...(setup
      ? { timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC' }
      : { remember }),
  })
  applyAuth(info)
  await refresh()
}
/** Upload a backup for inspection; XHR because fetch cannot report upload progress. */
export function uploadBackup<T>(path: string, file: File, progress: (share: number) => void) {
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', '/api/' + path)
    xhr.setRequestHeader('Content-Type', 'application/octet-stream')
    xhr.setRequestHeader('X-CSRF-Token', csrf)
    xhr.responseType = 'json'
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(event.loaded / event.total)
    }
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve(xhr.response as T)
      const detail = (xhr.response as { detail?: unknown } | null)?.detail
      reject(
        Object.assign(new Error(typeof detail === 'string' ? detail : '上传失败，请稍后重试。'), {
          status: xhr.status,
        }),
      )
    }
    xhr.onerror = () => reject(new Error('上传中断，请检查网络后重试。'))
    xhr.send(file)
  })
}
// Restoring replaces the whole workspace, so every old session and cached read is gone afterwards.
export async function restoreBackup(path: string, body: Record<string, unknown>) {
  const result = await request(path, 'POST', body)
  clearReadCache()
  clearNotificationCounts()
  Object.assign(state, empty())
  // The response carries a fresh session for the administrator kept or chosen by the restore.
  applyAuth(result)
  await refresh()
  return result as { restored: boolean; paused: boolean }
}
export async function saveAdministrator(
  username: string,
  currentPassword: string,
  newPassword: string,
) {
  const info = await request('auth/administrator', 'PUT', {
    username,
    current_password: currentPassword,
    ...(newPassword ? { new_password: newPassword } : {}),
  })
  applyAuth(info)
}
export async function setSession(value: boolean) {
  if (value) return
  if (signedIn.value) await request('auth/logout', 'POST')
  clearReadCache()
  clearNotificationCounts()
  signedIn.value = false
  Object.assign(state, empty())
  applyAuth(await request('auth/status'))
}
export function websiteName(id: string) {
  return websiteDefinition(id)?.name || '未知网站'
}
export function taskWebsiteLabel(task: Task) {
  const order = new Map(state.websites.map((website, index) => [website.id, index]))
  return (
    [...task.websiteIds]
      .sort((left, right) => (order.get(left) ?? Infinity) - (order.get(right) ?? Infinity))
      .map(websiteName)
      .join('、') || '待选择网站'
  )
}
function rule(task: Task) {
  return {
    scope: task.scope,
    groups: task.groups.map((g) => ({ all_of: g.all, any_of: g.any })),
    exclude: task.exclude,
    site_categories: Object.fromEntries(
      task.websiteIds.map((id) => {
        const scope = task.categoryScopes[id] || { mode: 'all', values: [] }
        return [id, { mode: scope.mode, values: scope.mode === 'specific' ? scope.values : [] }]
      }),
    ),
    authors_include: task.authorsInclude,
    authors_exclude: task.authorsExclude,
    case_sensitive: task.caseSensitive,
    mode: task.wholeWord ? 'english_word' : 'contains',
  }
}
function taskBody(task: Task) {
  return {
    name: task.name,
    description: task.description,
    website_ids: task.websiteIds,
    enabled: task.enabled,
    rule: rule(task),
    target_ids: task.targets,
  }
}
export async function refreshRuntime() {
  Object.assign(runtime, await request('manage/runtime'))
}
export async function refresh() {
  const data = await request('manage/workspace')
  state.websites = data.websites.map((w: any) => ({
    ...createWebsite(w.adapterId),
    ...w,
    lastSuccess: w.lastSuccess ? new Date(w.lastSuccess * 1000).toISOString() : '',
  }))
  state.collectors = Array.isArray(data.collectors) ? data.collectors : []
  state.tasks = data.tasks.map((t: any) => ({
    ...emptyTask(),
    id: t.id,
    websiteIds: t.website_ids,
    name: t.name,
    description: t.description,
    enabled: t.enabled,
    scope: t.rule.scope,
    groups: t.rule.groups.map((g: any) => ({ all: g.all_of, any: g.any_of })),
    exclude: t.rule.exclude,
    categoryScopes: Object.fromEntries(
      t.website_ids.map((id: string) => [
        id,
        t.rule.site_categories?.[id] || {
          mode: t.rule.categories?.length ? 'specific' : 'all',
          values: [...(t.rule.categories || [])],
        },
      ]),
    ),
    authorsInclude: t.rule.authors_include,
    authorsExclude: t.rule.authors_exclude,
    caseSensitive: t.rule.case_sensitive,
    wholeWord: t.rule.mode === 'english_word',
    targets: t.target_ids,
  }))
  state.targets = data.targets.map((t: any) => ({
    ...newTarget(t.kind),
    ...channelMeta[t.kind as keyof typeof channelMeta],
    id: t.id,
    name: t.name,
    channel: t.kind,
    enabled: t.enabled,
    configured: true,
    summary: t.config.include_summary,
    summaryLimit: t.config.summary_limit,
    group: t.config.group || 'SeekBell',
    security: t.config.security || 'tls',
    port: t.config.port || 465,
    responseMode: t.config.response_mode || 'json_ok',
  }))
  Object.assign(state.settings, data.settings)
  Object.assign(runtime, data.runtime)
}
export async function addWebsite(id: string) {
  await request('manage/websites', 'POST', { adapter_id: id })
  await refresh()
  notify('网站已保存到服务端。')
  return state.websites.find((w) => w.id === id)
}
export async function saveWebsite(
  website: InstalledWebsite,
  interval: number,
  enabled = website.enabled,
  hotlist?: HotlistSettingsInput,
  engineId?: EngineId,
) {
  await request('manage/websites/' + website.id, 'PUT', {
    interval,
    enabled,
    ...(engineId ? { engine_id: engineId } : {}),
    ...(hotlist ? { hotlist } : {}),
  })
  await refresh()
  notify(
    runtime.active
      ? '网站配置已保存，后台将按启停状态采集。'
      : '配置已保存；后台未运行，请查看运行中心。',
  )
}
export async function getWebsiteRemovePreview(id: string) {
  return request<import('./shared').WebsiteRemovePreview>(
    'manage/websites/' + id + '/remove-preview',
  )
}
export async function removeWebsite(
  id: string,
  options?: { deleteData?: boolean; confirmation?: string },
) {
  const body = options?.deleteData
    ? { delete_data: true, confirmation: options.confirmation }
    : undefined
  await request('manage/websites/' + id, 'DELETE', body)
  await refresh()
  notify(
    options?.deleteData
      ? '网站及相关业务数据已删除；重新添加后将重新建立基线。'
      : '网站已移除，当前运行周期已结束，历史身份与记录保留。',
  )
  return true
}
export async function saveTask(task: Task) {
  const result = await request(
    'manage/tasks' + (task.id ? '/' + task.id : ''),
    task.id ? 'PUT' : 'POST',
    taskBody(task),
  )
  await refresh()
  notify('任务已保存，将对之后首次发现的帖子生效。')
  return result
}
export async function setTaskEnabled(task: Task, value: boolean) {
  if (value && !task.targets.length) {
    notify('请先为任务选择通知目标。')
    return
  }
  try {
    await saveTask({ ...clone(task), enabled: value })
  } catch (error) {
    notify((error as Error).message)
  }
}
export async function removeTask(task: Task) {
  await request('manage/tasks/' + task.id, 'DELETE')
  await refresh()
  notify('任务已删除，历史保留。')
}
export async function saveTarget(target: Target, config: Record<string, unknown> = {}) {
  await request('manage/targets' + (target.id ? '/' + target.id : ''), target.id ? 'PUT' : 'POST', {
    name: target.name,
    kind: target.channel,
    enabled: target.enabled,
    config,
  })
  await refresh()
  notify('通知配置已加密保存；没有发送消息。')
}
export async function setTargetEnabled(target: Target, value: boolean) {
  try {
    await saveTarget({ ...clone(target), enabled: value })
  } catch (error) {
    notify((error as Error).message)
  }
}
export async function getTargetDeletePreview(id: string) {
  return request<import('./targetDeletion').TargetDeletePreview>(
    'manage/targets/' + id + '/delete-preview',
  )
}
export async function removeTarget(target: Target, confirmation: string) {
  await request('manage/targets/' + target.id, 'DELETE', { confirmation })
  await refresh()
  notify('目标已删除，历史记录保留。')
}
export async function getWebsiteTest(id: string) {
  return request<ConnectionCheck | null>('manage/websites/' + id + '/connection-test')
}
export async function testWebsite(id: string) {
  return request<ConnectionCheck>('manage/websites/' + id + '/connection-test', 'POST', {})
}
export async function getWebsiteHotlistTest(id: string, period?: string) {
  const query = period ? '?period=' + encodeURIComponent(period) : ''
  return request<ConnectionCheck | null>(
    'manage/websites/' + id + '/hotlist-connection-test' + query,
  )
}
export async function testWebsiteHotlist(id: string, period?: string) {
  return request<ConnectionCheck>(
    'manage/websites/' + id + '/hotlist-connection-test',
    'POST',
    period ? { period } : {},
  )
}
export interface OperationsResetResult {
  ok: boolean
  website_id: string
  source_id?: string
  state_generation: number
  reset_at: number
  fault_archived?: boolean
  site_cooldown_until: number | null
  site_cooldown_reason: string | null
  site_cooldown_code: string | null
  site_cooldown_label: string | null
}
export async function resetOperationsSource(websiteId: string) {
  return request<OperationsResetResult>(
    'manage/operations/sources/' + websiteId + '/reset',
    'POST',
    {},
  )
}
export async function resetOperationsHotlist(websiteId: string) {
  return request<OperationsResetResult>(
    'manage/operations/hotlists/' + websiteId + '/reset',
    'POST',
    {},
  )
}
export interface TargetResetResult {
  ok: boolean
  target_id: string
  reset_at: number
  fault_archived: boolean
}
export async function resetOperationsTarget(targetId: string) {
  return request<TargetResetResult>('manage/operations/targets/' + targetId + '/reset', 'POST', {})
}
export async function acknowledgeDelivery(eventId: string) {
  const res = await request<{
    ok: boolean
    id: string
    acknowledged: boolean
    acknowledged_at: number | null
  }>('manage/history/deliveries/' + encodeURIComponent(eventId) + '/acknowledge', 'POST', {})
  if (res.acknowledged) invalidateReadCache()
  return res
}
export async function acknowledgeAllFailedDeliveries() {
  const res = await request<{ ok: boolean; acknowledged: number; acknowledged_at: number }>(
    'manage/history/deliveries/acknowledge-all',
    'POST',
    {},
  )
  if (res.acknowledged > 0) invalidateReadCache()
  return res
}
export async function trialHistory(task: Task, limit: number) {
  const data = await request('manage/rules/history', 'POST', {
    website_ids: task.websiteIds,
    rule: rule(task),
    limit,
  })
  return {
    available: data.available as number,
    sampleCount: data.sample_count as number,
    fromAt: data.from_at ? new Date(data.from_at * 1000).toISOString() : '',
    toAt: data.to_at ? new Date(data.to_at * 1000).toISOString() : '',
    items: data.items.map((item: any) => ({
      sample: { ...item.sample, websiteId: item.website_id } as Sample,
      result: { ...matchResult(item.result), headline: item.explanation?.headline },
    })),
  }
}
function matchResult(data: any) {
  return {
    status: ({ match: 'yes', no_match: 'no', insufficient_data: 'unknown' } as const)[
      data.status as 'match' | 'no_match' | 'insufficient_data'
    ],
    reasons: [
      ...data.reasons.map(reasonText),
      ...(data.warnings?.includes('all_new_posts') ? ['未设置筛选条件，匹配全部帖子。'] : []),
    ] as string[],
  }
}
export async function evaluateTask(task: Task, sample: Sample) {
  const { websiteId, ...fields } = sample
  const data = await request('manage/rules/evaluate', 'POST', {
    rule: rule(task),
    post: fields,
    website_id: websiteId || task.websiteIds[0],
  })
  return matchResult(data)
}
export function formatTime(value: string) {
  if (!value) return '尚未记录'
  const format = (timeZone: string) =>
    new Intl.DateTimeFormat('zh-CN', {
      timeZone,
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(new Date(value))
  try {
    return format(state.settings.timezone)
  } catch {
    return format('UTC') + ' UTC'
  }
}
export const confirmation = ref<{
  title: string
  body: string
  label: string
  cancelLabel: string
  run: () => void
} | null>(null)
export function confirmAction(
  title: string,
  body: string,
  run: () => void,
  label = '确认',
  cancelLabel = '取消',
) {
  confirmation.value = { title, body, run, label, cancelLabel }
}
export function loadTelegramPreview(options: NotificationPreviewOptions) {
  const params = new URLSearchParams({
    include_summary: String(options.include_summary),
    summary_limit: String(options.summary_limit),
  })
  return request<TelegramPreviewMessage>('manage/notification-preview/telegram?' + params)
}
