export type EngineId = 'httpx' | 'cloakbrowser' | 'flaresolverr'
export type HotlistEngineId = 'follow' | EngineId

export interface EngineReference {
  website_id: string
  name: string
  roles: ('rss' | 'hotlist')[]
  hotlist_follows_rss: boolean
}

export interface EngineCheckView {
  status: string
  checked_at: number | null
  duration_ms: number | null
  error_code: string | null
  service_version: string | null
  browser_version: string | null
  client_version: string | null
  geoip_requested: boolean | null
  geoip_status: 'active' | 'inactive' | 'mismatch' | 'pending' | 'unverified' | null
  actual_timezone: string | null
  actual_locale: string | null
  idle_timeout: number | null
  shared_browser_running: boolean | null
  config_changed: boolean
}

export interface CloakBrowserConfig {
  cdp_url: string
  geoip: boolean
  connect_timeout: number
  fetch_timeout: number
  max_concurrency: number
}

export interface FlareSolverrConfig {
  url: string
  fetch_timeout: number
}

export interface CollectorEngineItem {
  id: EngineId
  label: string
  builtin: boolean
  enabled: boolean
  available: boolean
  status_code: string
  unavailable_reason: string | null
  capabilities: {
    formats: string[]
    geoip: boolean
    concurrency_limit: boolean
  }
  config: Record<string, any>
  revision: number
  client_version: string | null
  last_check: EngineCheckView | null
  references: EngineReference[]
}

export interface CollectorSummary {
  id: EngineId
  label: string
  builtin: boolean
  enabled: boolean
  available: boolean
  status_code: string
  unavailable_reason: string | null
}

export interface ComponentVersions {
  httpx: { version: string | null }
  playwright: { version: string | null }
  cloakbrowser: {
    service_version: string | null
    chromium_version: string | null
    checked_at: number | null
  }
  flaresolverr: {
    service_version: string | null
    checked_at: number | null
  }
}

export interface CollectorsPayload {
  engines: CollectorEngineItem[]
  components: ComponentVersions
}

export interface CollectorSaveResponse {
  engine: CollectorEngineItem
  components: ComponentVersions
}

export interface CollectorTestResponse {
  result: EngineCheckView
  persisted: boolean
  engine: CollectorEngineItem | null
  components: ComponentVersions | null
}

export const engineLabels: Record<EngineId, string> = {
  httpx: '原生 HTTPX',
  cloakbrowser: '外置 CloakBrowser',
  flaresolverr: '外置 FlareSolverr',
}

export const engineShortLabels: Record<EngineId, string> = {
  httpx: 'HTTPX',
  cloakbrowser: 'CloakBrowser',
  flaresolverr: 'FlareSolverr',
}

export function engineLabel(id: string | null | undefined): string {
  if (!id) return engineLabels.httpx
  return engineLabels[id as EngineId] || id
}

export function engineShortLabel(id: string | null | undefined): string {
  if (!id) return engineShortLabels.httpx
  return engineShortLabels[id as EngineId] || id
}

export function isConfigBlockedCode(code: string | null | undefined): boolean {
  return (
    code === 'engine_disabled' || code === 'engine_not_configured' || code === 'engine_unavailable'
  )
}

export function engineStatusText(statusCode: string | null | undefined): string {
  switch (statusCode) {
    case 'ok':
      return '可用'
    case 'engine_disabled':
      return '已禁用'
    case 'engine_not_configured':
      return '未配置'
    case 'engine_unavailable':
      return '不可用'
    default:
      return statusCode || '未知'
  }
}

export function geoipStatusLabel(status: EngineCheckView['geoip_status']): string {
  switch (status) {
    case 'active':
      return '已生效'
    case 'inactive':
      return '未启用'
    case 'mismatch':
      return '共享浏览器配置不一致'
    case 'pending':
      return '待首次启动生效'
    case 'unverified':
      return '无法确认是否生效'
    default:
      return '未检测'
  }
}

export function engineErrorText(code: string | null | undefined): string {
  switch (code) {
    case 'engine_disabled':
      return '所选采集引擎已在系统设置中禁用。'
    case 'engine_not_configured':
      return '所选采集引擎尚未完成地址等必要配置。'
    case 'engine_unavailable':
      return '当前采集引擎不可用，请检查系统设置 → 采集引擎。'
    case 'engine_unreachable':
      return '无法连接到外置采集引擎服务，请检查服务地址、容器网络和运行状态。'
    case 'cdp_connect_failed':
      return 'CDP 协议握手或浏览器连接失败，请确认外置 cloakserve 服务正常。'
    case 'browser_busy':
      return '浏览器采集任务并发已满，请稍后重试或调整并发与采集频率。'
    case 'license_concurrency_limit':
      return '外置 CloakBrowser 达到授权并发限制，请保持最大任务并发为 1 或释放其他客户端连接。'
    case 'page_load_timeout':
      return '外置引擎加载目标页面超时，可检查目标站可达性或适当增大采集总超时。'
    case 'engine_response_error':
      return '外置采集引擎返回了异常响应，请检查外置服务日志与版本。'
    case 'invalid_json':
      return '返回内容不是合法 JSON 数据，可能被拦截或接口格式变化。'
    case 'invalid_snapshot':
      return '热榜数据结构无效或缺少必需字段。'
    case 'task_cancelled':
      return '本次采集任务已取消。'
    case 'access_challenge':
      return '来源返回了安全验证页面，暂时无法自动读取。'
    case 'http_403':
      return '来源拒绝访问（403）。'
    case 'http_429':
      return '来源请求受限（429），正在退避。'
    case 'response_too_large':
      return '目标响应体积超过安全上限，已中止读取。'
    case 'unexpected_content_type':
      return '响应内容类型与预期不符，可能返回了网页而非数据接口。'
    default:
      return code ? `诊断代码：${code}` : '发生未知采集错误。'
  }
}

export function externalServiceStatusLabel(status: string | null | undefined): string {
  switch (status) {
    case 'builtin':
      return '内置引擎'
    case 'connected':
      return '外置服务已连接'
    case 'unreachable':
      return '外置服务不可达'
    case 'busy':
      return '外置服务繁忙'
    case 'unavailable':
      return '引擎不可用'
    default:
      return ''
  }
}

export function formatReference(ref: EngineReference): string {
  const parts: string[] = []
  if (ref.roles.includes('rss')) parts.push('新帖采集')
  if (ref.roles.includes('hotlist'))
    parts.push(ref.hotlist_follows_rss ? '社区热榜（跟随新帖）' : '社区热榜')
  return `${ref.name}（${parts.join('、')}）`
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms)) return ''
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(ms >= 10000 ? 1 : 2)} s`
}

export function formatTimingBreakdown(metrics: {
  duration_ms?: number | null
  connect_ms?: number | null
  page_ms?: number | null
}): string {
  const total = formatDuration(metrics.duration_ms)
  if (!total) return ''
  const subs: string[] = []
  if (metrics.connect_ms != null) subs.push('连接 ' + formatDuration(metrics.connect_ms))
  if (metrics.page_ms != null) subs.push('页面 ' + formatDuration(metrics.page_ms))
  return subs.length ? `${total}（${subs.join(' / ')}）` : total
}

export function validateServiceUrl(raw: string, label: string, required: boolean): string {
  const value = raw.trim()
  if (!value) return required ? `启用时请填写${label}。` : ''
  if (value.length > 256) return `${label}过长（最多 256 个字符）。`
  let parsed: URL
  try {
    parsed = new URL(value)
  } catch {
    return `${label}格式无效，请填写有效的 http:// 或 https:// 地址。`
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:')
    return `${label}仅支持 http:// 或 https:// 协议。`
  if (!parsed.hostname) return `${label}缺少主机名。`
  if (parsed.username || parsed.password) return `${label}不允许包含用户名或密码。`
  if (parsed.search || parsed.hash) return `${label}不允许包含查询参数或锚点。`
  return ''
}
