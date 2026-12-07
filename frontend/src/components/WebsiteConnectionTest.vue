<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { engineLabel, type EngineId } from '../collectors'
import { confirmAction, formatTime, getWebsiteTest, testWebsite } from '../store'
import type { ConnectionCheck } from '../shared'
import Icon from './Icon.vue'
import WebsiteConnectionResult from './WebsiteConnectionResult.vue'

const props = defineProps<{
  websiteId: string
  name: string
  savedEngineId?: EngineId
  draftEngineId?: EngineId
}>()
const current = ref<ConnectionCheck | null>(null)
const previous = ref<ConnectionCheck | null>(null)
const testing = ref(false)
const loading = ref(true)
const historyError = ref('')
const testError = ref('')
const now = ref(Date.now() / 1000)
let active = true
let revision = 0
let timer: ReturnType<typeof setInterval> | undefined
const savedEngine = computed<EngineId>(() => props.savedEngineId || 'httpx')
const hasUnsavedEngine = computed(
  () => !!props.draftEngineId && props.draftEngineId !== savedEngine.value,
)
const previousIsStaleCycle = computed(
  () =>
    !!previous.value &&
    (previous.value.is_current_cycle === false ||
      (!!previous.value.engine_id && previous.value.engine_id !== savedEngine.value)),
)
const latest = computed(() => current.value || previous.value)
const waiting = computed(() => (latest.value?.next_attempt_at || 0) > now.value)
const time = (value: number) => formatTime(new Date(value * 1000).toISOString())
const status = (result: ConnectionCheck) =>
  ({ success: '成功', failure: '失败', deferred: '已延后', unknown: '未完成' })[result.status]

async function loadHistory() {
  const read = ++revision
  loading.value = true
  try {
    const result = await getWebsiteTest(props.websiteId)
    if (active && read === revision) previous.value = result
  } catch (error) {
    if (active && read === revision) historyError.value = (error as Error).message
  } finally {
    if (active && read === revision) loading.value = false
  }
}
watch(
  () => props.savedEngineId,
  () => {
    current.value = null
    testError.value = ''
    loadHistory()
  },
)
async function runTest() {
  if (!active || testing.value) return
  ++revision
  if (current.value) previous.value = current.value
  current.value = null
  testing.value = true
  loading.value = false
  testError.value = ''
  historyError.value = ''
  try {
    const result = await testWebsite(props.websiteId)
    if (active) current.value = result
  } catch (error) {
    if (active) testError.value = (error as Error).message
  } finally {
    if (active) {
      testing.value = false
      now.value = Date.now() / 1000
    }
  }
}
function test() {
  if (testing.value) return
  const engineNote = `实际使用已保存引擎「${engineLabel(savedEngine.value)}」。`
  const draftNote = hasUnsavedEngine.value
    ? `注意：表单中的「${engineLabel(props.draftEngineId)}」尚未保存，本次不会使用草稿配置。`
    : ''
  confirmAction(
    '测试 ' + props.name + ' 官方 RSS 连接？',
    [
      engineNote,
      draftNote,
      props.websiteId === 'linuxdo'
        ? '将请求一次官方 RSS，每 60 秒最多测试一次；可提前验证连接，仍遵守站点要求的等待时间（含 429 限流与 Retry-After）；不会启用网站，也不会改变历史、去重或基线。'
        : '将请求一次官方 RSS（2 秒防连点间隔），不会启用网站，也不会改变后台采集周期、历史、去重或基线。',
    ]
      .filter(Boolean)
      .join(''),
    runTest,
    '确认测试连接',
  )
}
onMounted(() => {
  loadHistory()
  timer = setInterval(() => (now.value = Date.now() / 1000), 1000)
})
onBeforeUnmount(() => {
  active = false
  clearInterval(timer)
})
</script>
<template>
  <section class="drawer-section website-connection-test" aria-label="连接测试">
    <div class="drawer-section-title">
      <h3>连接测试</h3>
      <span class="small-badge neutral">不采集入库</span>
    </div>
    <p class="field-help">
      本次测试使用已保存的新帖引擎：<strong>{{ engineLabel(savedEngine) }}</strong
      >。
      <template v-if="websiteId === 'linuxdo'">
        每 60 秒最多测试一次，遵守站点等待时间（含 429 限流与 Retry-After），不影响历史与基线。
      </template>
      <template v-else> 与后台正式采集复用同一套抓取和解析逻辑，不影响历史、基线和去重。 </template>
    </p>
    <div v-if="hasUnsavedEngine" class="info-note connection-draft-warn" role="status">
      <Icon name="alert" :size="16" />
      <p>
        当前存在未保存的引擎修改（草稿：{{ engineLabel(draftEngineId) }}）；测试仍使用已保存的「{{
          engineLabel(savedEngine)
        }}」，如需测试新引擎请先保存设置。
      </p>
    </div>
    <div class="website-test-row">
      <button class="button" :disabled="testing" @click="test">
        <Icon name="refresh" :size="16" :class="{ spinning: testing }" />{{
          testing ? '测试中…' : '测试连接'
        }}
      </button>
    </div>
    <p v-if="testing" class="small-note" role="status">正在检查 RSS 连接与解析…</p>
    <p v-else-if="testError" class="form-errors" role="alert">{{ testError }}</p>
    <WebsiteConnectionResult v-else-if="current" :result="current" kind="rss" />
    <p v-else class="small-note">
      {{
        loading
          ? '正在读取上次测试记录…'
          : previousIsStaleCycle
            ? `当前引擎（${engineLabel(savedEngine)}）尚未测试，点击“测试连接”验证新引擎。`
            : '本次尚未测试，点击“测试连接”检查当前连接。'
      }}
    </p>
    <p v-if="!testing && waiting && latest" class="small-note connection-cooldown">
      下次可测试时间：{{ time(latest.next_attempt_at)
      }}<template v-if="latest.wait_label">（{{ latest.wait_label }}）</template>
    </p>
    <p v-if="historyError" class="small-note" role="alert">
      上次测试记录读取失败：{{ historyError }}。可点击“测试连接”检查当前连接。
    </p>
    <details v-if="!testing && !current && previous" class="connection-history">
      <summary>
        <span>
          {{
            previousIsStaleCycle
              ? `历史测试（旧周期 · ${engineLabel(previous.engine_id)} · ${status(previous)}）`
              : `上次测试 · ${status(previous)}`
          }}
        </span>
        <span>{{ time(previous.started_at) }}</span>
      </summary>
      <p class="small-note">
        {{
          previousIsStaleCycle
            ? '此记录来自切换引擎或状态重置之前，不代表当前引擎的运行状态。'
            : '仅代表当时的检查结果，不代表当前连接状态。'
        }}
      </p>
      <WebsiteConnectionResult :result="previous" historical kind="rss" />
    </details>
  </section>
</template>
<style scoped>
.connection-draft-warn {
  margin-bottom: 12px;
}
.connection-history {
  margin-top: 14px;
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 12px;
}
.connection-history summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.8;
}
.connection-history summary span + span {
  margin-left: 12px;
}
.connection-history .match-result {
  margin-top: 8px;
}
</style>
