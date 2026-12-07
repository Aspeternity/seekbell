<script setup lang="ts">
import { computed } from 'vue'
import {
  engineErrorText,
  engineLabel,
  externalServiceStatusLabel,
  formatTimingBreakdown,
} from '../collectors'
import { formatTime } from '../store'
import type { ConnectionCheck } from '../shared'

const props = defineProps<{
  result: ConnectionCheck
  historical?: boolean
  kind?: 'rss' | 'hotlist'
}>()
const time = (value: number) => formatTime(new Date(value * 1000).toISOString())
const isHotlist = computed(() => props.kind === 'hotlist' || !!props.result.period)
const metricsLine = computed(() => {
  const parts: string[] = []
  if (props.result.engine_label || props.result.engine_id)
    parts.push('引擎：' + (props.result.engine_label || engineLabel(props.result.engine_id)))
  const svc = externalServiceStatusLabel(props.result.external_service_status)
  if (svc) parts.push(svc)
  if (props.result.http_status != null) parts.push('HTTP ' + props.result.http_status)
  const timing = formatTimingBreakdown(props.result)
  if (timing) parts.push('耗时 ' + timing)
  return parts.join(' · ')
})
const sourceLine = computed(() => {
  const parts: string[] = []
  if (props.result.source_label) parts.push('来源：' + props.result.source_label)
  if (props.result.data_format) parts.push('格式：' + props.result.data_format.toUpperCase())
  return parts.join(' · ')
})
</script>
<template>
  <div
    class="match-result"
    :class="historical ? 'connection-past' : result.status === 'success' ? 'yes' : 'unknown'"
    :role="historical ? undefined : 'status'"
  >
    <strong>
      {{ historical ? '当时结果：' : ''
      }}{{
        result.status === 'success'
          ? isHotlist
            ? '热榜连接与解析成功'
            : 'RSS 连接与解析成功'
          : result.status === 'failure'
            ? '连接测试失败'
            : result.status === 'deferred'
              ? '连接测试已延后'
              : '连接测试未完成'
      }}
    </strong>
    <p v-if="result.status === 'success'">
      {{
        isHotlist
          ? `有效榜单条目 ${result.item_count} 条，仅检查，不影响正式缓存与刷新计划。`
          : `有效帖子 ${result.item_count} 条，仅检查，未入库。`
      }}
    </p>
    <p v-else-if="result.status === 'deferred' && result.code === 'browser_busy'">
      外置浏览器并发已满，{{ historical ? '当时' : '本次' }}连接测试已延后。
    </p>
    <p v-else-if="result.status === 'deferred' && result.code === 'server_retry_after'">
      来源要求稍后再试（Retry-After），{{ historical ? '当时' : '本次' }}连接测试已延后。
    </p>
    <p v-else-if="result.status === 'deferred' && result.code === 'http_429'">
      来源请求受限（HTTP 429），{{ historical ? '当时' : '本次' }}连接测试已延后。
    </p>
    <p v-else-if="result.status === 'deferred' && result.code === 'manual_cooldown'">
      手动连接测试过于频繁（每 2 秒最多一次），{{ historical ? '当时' : '本次' }}连接测试已延后。
    </p>
    <p v-else-if="result.status === 'deferred'">
      {{ historical ? '当时' : '当前' }}来源正在处理其他请求或等待请求间隔。
    </p>
    <p v-else-if="result.code === 'access_challenge'">
      来源要求 Cloudflare 验证，{{
        historical ? '当时未能自动读取。' : '当前无法自动读取，稍后可重试。'
      }}
    </p>
    <p v-else-if="result.code === 'http_403'">
      来源{{ historical ? '当时' : '' }}拒绝访问（403）。
    </p>
    <p v-else-if="result.code === 'http_429'">
      来源{{ historical ? '当时' : '' }}请求受限（429）。
    </p>
    <p v-else-if="result.status === 'unknown'">检查未完成，无法确定连接状态，请重新测试。</p>
    <p v-else>
      {{ engineErrorText(result.code) }}
      <template v-if="result.code">（{{ result.code }}）</template>
    </p>
    <p v-if="metricsLine">{{ metricsLine }}</p>
    <p v-if="sourceLine">{{ sourceLine }}</p>
    <p>{{ historical ? '测试时间' : '本次测试' }}：{{ time(result.started_at) }}</p>
  </div>
</template>
<style scoped>
.connection-past {
  background: var(--surface);
  border-color: var(--border);
  color: var(--muted);
}
</style>
