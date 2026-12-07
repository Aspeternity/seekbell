<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import AppSelect from './AppSelect.vue'
import Icon from './Icon.vue'
import WebsiteConnectionResult from './WebsiteConnectionResult.vue'
import {
  engineLabel,
  engineStatusText,
  type CollectorSummary,
  type EngineId,
  type HotlistEngineId,
} from '../collectors'
import type { HotlistConfiguration, HotlistDraft } from '../hotlistSettings'
import type { ConnectionCheck } from '../shared'
import { confirmAction, formatTime, getWebsiteHotlistTest, testWebsiteHotlist } from '../store'

const props = defineProps<{
  config: HotlistConfiguration
  modelValue: HotlistDraft
  collectors?: CollectorSummary[]
  rssEngineId?: EngineId
  websiteId?: string
  websiteName?: string
  savedHotlistEngineId?: HotlistEngineId
  savedRssEngineId?: EngineId
  disabled?: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [value: HotlistDraft]
  openCollectors: []
}>()
const effectiveRssEngine = computed<EngineId>(() => props.rssEngineId || 'httpx')
const effectiveHotlistEngine = computed<EngineId>(() =>
  props.modelValue.engine_id === 'follow'
    ? effectiveRssEngine.value
    : (props.modelValue.engine_id as EngineId),
)
const savedHotlistSetting = computed<HotlistEngineId>(
  () => props.savedHotlistEngineId || props.config.engine_id || 'httpx',
)
const savedEffectiveHotlistEngine = computed<EngineId>(() =>
  savedHotlistSetting.value === 'follow'
    ? props.savedRssEngineId || 'httpx'
    : (savedHotlistSetting.value as EngineId),
)
const hasUnsavedHotlistEngine = computed(
  () =>
    props.modelValue.engine_id !== savedHotlistSetting.value ||
    effectiveHotlistEngine.value !== savedEffectiveHotlistEngine.value,
)
const effectiveCollector = computed(() =>
  (props.collectors || []).find((item) => item.id === effectiveHotlistEngine.value),
)
const engineOptions = computed(() => {
  const list = props.collectors?.length
    ? props.collectors
    : [
        {
          id: 'httpx' as EngineId,
          label: '原生 HTTPX',
          builtin: true,
          enabled: true,
          available: true,
          status_code: 'ok',
          unavailable_reason: null,
        },
      ]
  const rssAvailable = list.find((item) => item.id === effectiveRssEngine.value)?.available ?? true
  return [
    {
      value: 'follow' as HotlistEngineId,
      label: `跟随新帖采集引擎（当前：${engineLabel(effectiveRssEngine.value)}）`,
      disabled: !rssAvailable && props.config.engine_id !== 'follow',
    },
    ...list.map((item) => ({
      value: item.id as HotlistEngineId,
      label: item.available ? item.label : `${item.label}（${engineStatusText(item.status_code)}）`,
      disabled: !item.available && props.config.engine_id !== item.id,
    })),
  ]
})

// Independent hotlist connection test state (never touches formal cache or schedule)
const testPeriod = ref(props.config.periods[0]?.id || '')
const current = ref<ConnectionCheck | null>(null)
const previous = ref<ConnectionCheck | null>(null)
const testing = ref(false)
const loading = ref(false)
const testError = ref('')
const now = ref(Date.now() / 1000)
let active = true
let probeSeq = 0
let timer: ReturnType<typeof setInterval> | undefined

const periodOptions = computed(() =>
  props.config.periods.map((p) => ({ value: p.id, label: p.label })),
)
const previousIsStaleCycle = computed(
  () =>
    !!previous.value &&
    (previous.value.is_current_cycle === false ||
      (!!previous.value.engine_id &&
        previous.value.engine_id !== savedEffectiveHotlistEngine.value)),
)
const latest = computed(() => current.value || previous.value)
const waiting = computed(() => (latest.value?.next_attempt_at || 0) > now.value)
const time = (value: number) => formatTime(new Date(value * 1000).toISOString())
const statusText = (result: ConnectionCheck) =>
  ({ success: '成功', failure: '失败', deferred: '已延后', unknown: '未完成' })[result.status]

async function loadHotlistHistory() {
  if (!props.websiteId || !testPeriod.value) return
  const seq = ++probeSeq
  loading.value = true
  try {
    const res = await getWebsiteHotlistTest(props.websiteId, testPeriod.value)
    if (active && seq === probeSeq) previous.value = res
  } catch {
    if (active && seq === probeSeq) previous.value = null
  } finally {
    if (active && seq === probeSeq) loading.value = false
  }
}

watch([() => props.websiteId, testPeriod, savedEffectiveHotlistEngine], () => {
  current.value = null
  testError.value = ''
  loadHotlistHistory()
})

async function runHotlistTest() {
  if (!active || testing.value || !props.websiteId) return
  ++probeSeq
  if (current.value) previous.value = current.value
  current.value = null
  testing.value = true
  loading.value = false
  testError.value = ''
  try {
    const res = await testWebsiteHotlist(props.websiteId, testPeriod.value || undefined)
    if (active) current.value = res
  } catch (error) {
    if (active) testError.value = (error as Error).message
  } finally {
    if (active) {
      testing.value = false
      now.value = Date.now() / 1000
    }
  }
}

function triggerHotlistTest() {
  if (testing.value || !props.websiteId) return
  const periodLabel =
    props.config.periods.find((p) => p.id === testPeriod.value)?.label || testPeriod.value
  const followHint = savedHotlistSetting.value === 'follow' ? '（跟随新帖）' : ''
  const draftHint = hasUnsavedHotlistEngine.value
    ? `当前表单中的热榜引擎草稿尚未保存，本次仍使用已保存配置。`
    : ''
  const limitHint =
    props.websiteId === 'linuxdo'
      ? '每 60 秒最多测试一次，仍遵守站点 429 限流与 Retry-After 等待时间。'
      : ''
  confirmAction(
    `测试 ${props.websiteName || props.websiteId} ${periodLabel}热榜连接？`,
    `将使用已保存的热榜引擎「${engineLabel(savedEffectiveHotlistEngine.value)}」${followHint}检查数据获取与解析。${draftHint}${limitHint}不影响正式热榜缓存、刷新计划与新帖采集。`,
    runHotlistTest,
    '确认测试热榜',
  )
}

onMounted(() => {
  if (!testPeriod.value && props.config.periods.length) {
    testPeriod.value = props.config.periods[0]!.id
  }
  loadHotlistHistory()
  timer = setInterval(() => (now.value = Date.now() / 1000), 1000)
})
onBeforeUnmount(() => {
  active = false
  clearInterval(timer)
})

function selectEngine(value: HotlistEngineId) {
  emit('update:modelValue', {
    ...props.modelValue,
    engine_id: value,
  })
}
function mode(value: 'recommended' | 'custom') {
  emit('update:modelValue', {
    ...props.modelValue,
    mode: value,
    minutes:
      value === 'recommended'
        ? Object.fromEntries(props.config.periods.map((p) => [p.id, p.recommended_seconds / 60]))
        : { ...props.modelValue.minutes },
  })
}
function minutes(id: string, event: Event) {
  emit('update:modelValue', {
    ...props.modelValue,
    minutes: {
      ...props.modelValue.minutes,
      [id]: Number((event.target as HTMLInputElement).value),
    },
  })
}
</script>
<template>
  <section class="drawer-section website-hotlist-settings" aria-label="社区热榜配置">
    <div class="drawer-section-title">
      <h3>社区热榜</h3>
      <button
        v-if="modelValue.mode === 'custom'"
        class="text-link"
        :disabled="disabled"
        @click="mode('recommended')"
      >
        恢复推荐
      </button>
    </div>
    <p class="field-help hotlist-provider">
      来源：<a :href="config.provider_url" target="_blank" rel="noopener noreferrer">{{
        config.provider
      }}</a>
    </p>
    <label class="field-label" for="hotlist-engine">采集引擎</label>
    <AppSelect
      id="hotlist-engine"
      aria-label="热榜采集引擎"
      :model-value="modelValue.engine_id"
      :options="engineOptions"
      :disabled="disabled"
      @update:model-value="selectEngine"
    />
    <p class="field-help hotlist-engine-help">
      可独立选择热榜采集引擎，或跟随新帖采集引擎；切换引擎不会清除已有热榜缓存。
    </p>
    <div
      v-if="effectiveCollector && !effectiveCollector.available"
      class="info-note hotlist-engine-warn"
      role="status"
    >
      <Icon name="alert" :size="17" />
      <p>
        当前热榜实际引擎「{{ engineLabel(effectiveHotlistEngine) }}」不可用（{{
          engineStatusText(effectiveCollector.status_code)
        }}），将保留已有缓存直到恢复。
        <button type="button" class="text-link" @click="emit('openCollectors')">
          前往采集引擎设置
        </button>
      </p>
    </div>
    <label class="field-label" for="hotlist-refresh-mode">刷新设置</label>
    <AppSelect
      id="hotlist-refresh-mode"
      aria-label="热榜刷新设置"
      :model-value="modelValue.mode"
      :options="[
        { value: 'recommended', label: '使用推荐设置' },
        { value: 'custom', label: '自定义' },
      ]"
      :disabled="disabled"
      @update:model-value="mode"
    />
    <div class="hotlist-period-settings">
      <div v-for="period in config.periods" :key="period.id" class="hotlist-period-setting">
        <label :for="'hotlist-interval-' + period.id">{{ period.label }}榜</label>
        <span v-if="modelValue.mode === 'recommended'" class="hotlist-recommended">
          每 {{ period.recommended_seconds / 60 }} 分钟更新
        </span>
        <div v-else class="hotlist-custom-period">
          <div class="unit-input">
            <input
              :id="'hotlist-interval-' + period.id"
              class="text-input"
              type="number"
              inputmode="numeric"
              :aria-label="period.label + '榜刷新间隔'"
              :value="modelValue.minutes[period.id]"
              :min="period.minimum_seconds / 60"
              max="1440"
              step="1"
              :disabled="disabled"
              @input="minutes(period.id, $event)"
            /><span>分钟</span>
          </div>
          <span class="small-note">至少 {{ period.minimum_seconds / 60 }} 分钟</span>
        </div>
      </div>
    </div>
    <p class="field-help">
      仅在查看该榜单时按间隔更新，多个页面共用结果。此设置独立于新帖采集，不影响任务推送；
      来源限流时会延后重试。
    </p>

    <div v-if="websiteId" class="hotlist-test-box" aria-label="热榜连接测试">
      <div class="drawer-section-title">
        <h4>热榜连接测试</h4>
        <span class="small-badge neutral">不改缓存</span>
      </div>
      <p class="field-help">
        实际使用已保存引擎：<strong>{{ engineLabel(savedEffectiveHotlistEngine) }}</strong
        >{{ savedHotlistSetting === 'follow' ? '（跟随新帖）' : '' }}。<template
          v-if="websiteId === 'linuxdo'"
          >与新帖连接测试共用 60 秒手动冷却，遵守站点 429 限流与 Retry-After 等待时间。</template
        >
      </p>
      <div v-if="hasUnsavedHotlistEngine" class="info-note hotlist-draft-warn" role="status">
        <Icon name="alert" :size="16" />
        <p>
          热榜引擎草稿尚未保存，测试仍使用已保存引擎「{{
            engineLabel(savedEffectiveHotlistEngine)
          }}」；请先保存设置后再测试新引擎。
        </p>
      </div>
      <div class="hotlist-test-controls">
        <AppSelect
          v-if="periodOptions.length > 1"
          v-model="testPeriod"
          aria-label="测试榜单周期"
          :options="periodOptions"
          :disabled="testing"
        />
        <button type="button" class="button" :disabled="testing" @click="triggerHotlistTest">
          <Icon name="refresh" :size="15" :class="{ spinning: testing }" />{{
            testing ? '测试中…' : '测试热榜连接'
          }}
        </button>
      </div>
      <p v-if="testing" class="small-note" role="status">正在检查热榜数据获取与解析…</p>
      <p v-else-if="testError" class="form-errors" role="alert">{{ testError }}</p>
      <WebsiteConnectionResult v-else-if="current" :result="current" kind="hotlist" />
      <p v-else-if="!loading && previousIsStaleCycle" class="small-note">
        当前热榜引擎（{{ engineLabel(savedEffectiveHotlistEngine) }}）尚未测试。
      </p>
      <p v-if="!testing && waiting && latest" class="small-note">
        下次可测试时间：{{ time(latest.next_attempt_at)
        }}<template v-if="latest.wait_label">（{{ latest.wait_label }}）</template>
      </p>
      <details v-if="!testing && !current && previous" class="hotlist-history">
        <summary>
          <span>
            {{
              previousIsStaleCycle
                ? `历史测试（旧周期 · ${engineLabel(previous.engine_id)} · ${statusText(previous)}）`
                : `上次热榜测试 · ${statusText(previous)}`
            }}
          </span>
          <span>{{ time(previous.started_at) }}</span>
        </summary>
        <WebsiteConnectionResult :result="previous" historical kind="hotlist" />
      </details>
    </div>
  </section>
</template>
<style scoped>
.hotlist-provider {
  margin-bottom: 18px;
}
.hotlist-provider a {
  color: var(--accent);
  overflow-wrap: anywhere;
}
.hotlist-engine-help {
  margin-bottom: 14px;
}
.hotlist-engine-warn {
  margin-bottom: 14px;
}
.hotlist-period-settings {
  margin-top: 14px;
}
.hotlist-period-setting {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 14px 0;
  border-bottom: 1px solid #eff0f2;
}
.hotlist-period-setting:last-child {
  border-bottom: 0;
}
.hotlist-period-setting > label {
  font-size: 13px;
  color: #4d5762;
}
.hotlist-recommended {
  font-size: 13px;
  color: #6f7885;
}
.hotlist-custom-period {
  display: grid;
  gap: 6px;
}
.hotlist-custom-period .text-input {
  width: 110px;
  min-width: 0;
}
.hotlist-custom-period .small-note {
  margin: 0;
}
.hotlist-test-box {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px dashed var(--border);
}
.hotlist-test-box h4 {
  margin: 0;
  font-size: 13px;
  font-weight: 600;
}
.hotlist-draft-warn {
  margin-bottom: 10px;
}
.hotlist-test-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-top: 8px;
}
.hotlist-history {
  margin-top: 10px;
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 10px 12px;
}
.hotlist-history summary {
  cursor: pointer;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.7;
}
.hotlist-history summary span + span {
  margin-left: 10px;
}
.hotlist-history .match-result {
  margin-top: 8px;
}
</style>
