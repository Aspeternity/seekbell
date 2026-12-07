import type { CollectorSummary, EngineId } from './collectors'
import type { OverviewModule } from './overviewPreferences'
import type { Task } from './model'
import type { InstalledWebsite } from './websites'
export type Channel = 'telegram' | 'bark' | 'smtp' | 'webhook'
export interface Target {
  id: string
  name: string
  channel: Channel
  type: string
  icon: string
  color: string
  enabled: boolean
  configured: boolean
  summary: boolean
  summaryLimit: number
  group: string
  security: 'tls' | 'starttls' | 'plain'
  port: number
  responseMode: 'json_ok' | 'status'
  lastTest: string
}
export interface WorkspaceState {
  tasks: Task[]
  targets: Target[]
  websites: InstalledWebsite[]
  collectors: CollectorSummary[]
  settings: {
    workspaceName: string
    workspaceDescription: string
    timezone: string
    overviewModules: OverviewModule[]
  }
}
export const channelMeta = {
  telegram: {
    type: 'Telegram Bot',
    icon: 'send',
    color: 'blue',
    description: '把新消息送到你的 Telegram 对话',
  },
  bark: { type: 'Bark', icon: 'phone', color: 'purple', description: '让 iPhone 第一时间告诉你' },
  smtp: { type: 'SMTP', icon: 'mail', color: 'orange', description: '通过你自己的邮件服务发送' },
  webhook: {
    type: 'Webhook',
    icon: 'code',
    color: 'green',
    description: '连接你的自动化与自托管服务',
  },
} as const
export const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value))
export function newTarget(channel: Channel = 'telegram'): Target {
  return {
    id: '',
    name: '',
    channel,
    ...channelMeta[channel],
    enabled: true,
    configured: false,
    summary: false,
    summaryLimit: 300,
    group: 'SeekBell',
    security: 'tls',
    port: 465,
    responseMode: 'json_ok',
    lastTest: '',
  }
}

export interface ConnectionCheck {
  started_at: number
  finished_at: number | null
  next_attempt_at: number
  status: 'success' | 'failure' | 'unknown' | 'deferred'
  code: string | null
  item_count: number | null
  engine_id?: EngineId
  engine_label?: string
  configured_engine_id?: EngineId
  configured_engine_label?: string
  hotlist_engine_setting?: string
  follows_rss?: boolean
  external_service_status?:
    | 'builtin'
    | 'connected'
    | 'unreachable'
    | 'busy'
    | 'unavailable'
    | 'unknown'
  data_format?: 'rss' | 'json'
  source_url?: string | null
  source_label?: string | null
  period?: string
  period_label?: string
  duration_ms?: number | null
  connect_ms?: number | null
  page_ms?: number | null
  http_status?: number | null
  state_generation?: number | null
  current_generation?: number
  is_current_cycle?: boolean
  wait_reason?: string | null
  wait_label?: string | null
  wait_code?: string | null
  site_limit_until?: number | null
  site_limit_reason?: string | null
  site_limit_label?: string | null
}

export interface WebsiteRemovePreview {
  website_id: string
  name: string
  linked_tasks: { id: string; name: string; enabled: boolean }[]
  can_remove: boolean
  active_leased_deliveries: number
  can_delete_data: boolean
  counts: {
    posts: number
    source_items: number
    rule_hits: number
    task_evaluations: number
    outbox: number
    pending_outbox: number
    delivered_posts: number
    manual_deliveries: number
    source_runs: number
    probes: number
    system_events: number
    hotlist_snapshots: number
    seen_posts: number
  }
  total_records: number
  site_cooldown_preserved: boolean
  site_cooldown_until: number | null
  confirmation: string
}
