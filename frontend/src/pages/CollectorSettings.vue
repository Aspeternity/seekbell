<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import {
  engineErrorText,
  engineStatusText,
  formatDuration,
  formatReference,
  geoipStatusLabel,
  validateServiceUrl,
  type CollectorEngineItem,
  type CollectorSaveResponse,
  type CollectorsPayload,
  type CollectorTestResponse,
  type ComponentVersions,
  type EngineCheckView,
  type EngineReference,
} from '../collectors'
import FormFeedback from '../components/FormFeedback.vue'
import Icon from '../components/Icon.vue'
import ReadRegion from '../components/ReadRegion.vue'
import SettingsSaveBar from '../components/SettingsSaveBar.vue'
import Toggle from '../components/Toggle.vue'
import { stamp } from '../settings'
import { confirmAction, refresh, request } from '../store'
import { untilShown } from '../viewReady'

interface CloakDraft {
  enabled: boolean
  cdp_url: string
  geoip: boolean
  connect_timeout: number
  fetch_timeout: number
  max_concurrency: number
}

interface FlareDraft {
  enabled: boolean
  url: string
  fetch_timeout: number
}

const emit = defineEmits<{ dirty: [value: boolean] }>()

let active = true
onBeforeUnmount(() => {
  active = false
})

const loading = ref(false)
const loadError = ref('')
const engines = ref<CollectorEngineItem[]>([])
const components = ref<ComponentVersions | null>(null)

const httpxEngine = computed(() => engines.value.find((e) => e.id === 'httpx'))
const cloakSaved = computed(() => engines.value.find((e) => e.id === 'cloakbrowser'))
const flareSaved = computed(() => engines.value.find((e) => e.id === 'flaresolverr'))

const cloakDraft = reactive<CloakDraft>({
  enabled: false,
  cdp_url: '',
  geoip: false,
  connect_timeout: 10,
  fetch_timeout: 60,
  max_concurrency: 1,
})

const flareDraft = reactive<FlareDraft>({
  enabled: false,
  url: '',
  fetch_timeout: 60,
})

const cloakBusy = ref(false)
const cloakError = ref('')
const cloakReloadable = ref(false)
const cloakDone = ref(false)
const cloakTesting = ref(false)
const cloakLiveCheck = ref<{ result: EngineCheckView; persisted: boolean } | null>(null)

const flareBusy = ref(false)
const flareError = ref('')
const flareReloadable = ref(false)
const flareDone = ref(false)
const flareTesting = ref(false)
const flareLiveCheck = ref<{ result: EngineCheckView; persisted: boolean } | null>(null)

function cloakDraftOf(item: CollectorEngineItem): CloakDraft {
  return {
    enabled: Boolean(item.enabled),
    cdp_url: String(item.config?.cdp_url ?? ''),
    geoip: Boolean(item.config?.geoip ?? false),
    connect_timeout: Number(item.config?.connect_timeout ?? 10),
    fetch_timeout: Number(item.config?.fetch_timeout ?? 60),
    max_concurrency: Number(item.config?.max_concurrency ?? 1),
  }
}

function flareDraftOf(item: CollectorEngineItem): FlareDraft {
  return {
    enabled: Boolean(item.enabled),
    url: String(item.config?.url ?? ''),
    fetch_timeout: Number(item.config?.fetch_timeout ?? 60),
  }
}

function applyPayload(data: CollectorsPayload) {
  engines.value = data.engines
  components.value = data.components
  const cloak = data.engines.find((e) => e.id === 'cloakbrowser')
  if (cloak) Object.assign(cloakDraft, cloakDraftOf(cloak))
  const flare = data.engines.find((e) => e.id === 'flaresolverr')
  if (flare) Object.assign(flareDraft, flareDraftOf(flare))
  cloakLiveCheck.value = null
  flareLiveCheck.value = null
}

function replaceEngine(updated: CollectorEngineItem, nextComponents?: ComponentVersions | null) {
  engines.value = engines.value.map((item) => (item.id === updated.id ? updated : item))
  if (nextComponents) components.value = nextComponents
  if (updated.id === 'cloakbrowser') Object.assign(cloakDraft, cloakDraftOf(updated))
  if (updated.id === 'flaresolverr') Object.assign(flareDraft, flareDraftOf(updated))
}

const cloakDirty = computed(
  () =>
    !!cloakSaved.value &&
    JSON.stringify({ ...cloakDraft }) !== JSON.stringify(cloakDraftOf(cloakSaved.value)),
)
const flareDirty = computed(
  () =>
    !!flareSaved.value &&
    JSON.stringify({ ...flareDraft }) !== JSON.stringify(flareDraftOf(flareSaved.value)),
)

watch(
  [cloakDirty, flareDirty],
  ([c, f]) => {
    emit('dirty', c || f)
    if (c) cloakDone.value = false
    if (f) flareDone.value = false
  },
  { immediate: true },
)

watch(
  () => ({ ...cloakDraft }),
  () => {
    cloakError.value = ''
    cloakReloadable.value = false
  },
  { deep: true },
)

watch(
  () => ({ ...flareDraft }),
  () => {
    flareError.value = ''
    flareReloadable.value = false
  },
  { deep: true },
)

async function load() {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  cloakError.value = ''
  flareError.value = ''
  cloakReloadable.value = false
  flareReloadable.value = false
  try {
    const data = await request<CollectorsPayload>('manage/collectors')
    if (active) applyPayload(data)
  } catch (e) {
    if (active) loadError.value = (e as Error).message
  } finally {
    if (active) loading.value = false
  }
}

function reloadAll() {
  if (cloakDirty.value || flareDirty.value) {
    confirmAction('重新读取采集引擎配置？', '尚未保存的修改将丢失。', load, '放弃修改并读取')
  } else {
    void load()
  }
}

function discardCloak() {
  if (!cloakSaved.value || cloakBusy.value) return
  confirmAction(
    '放弃 CloakBrowser 修改？',
    '将恢复为最近读取的配置。',
    () => {
      if (cloakSaved.value) Object.assign(cloakDraft, cloakDraftOf(cloakSaved.value))
      cloakError.value = ''
      cloakLiveCheck.value = null
    },
    '放弃修改',
  )
}

function discardFlare() {
  if (!flareSaved.value || flareBusy.value) return
  confirmAction(
    '放弃 FlareSolverr 修改？',
    '将恢复为最近读取的配置。',
    () => {
      if (flareSaved.value) Object.assign(flareDraft, flareDraftOf(flareSaved.value))
      flareError.value = ''
      flareLiveCheck.value = null
    },
    '放弃修改',
  )
}

function validateCloak(draft: CloakDraft, requireUrl = draft.enabled): string {
  const urlErr = validateServiceUrl(draft.cdp_url, 'CDP 服务地址', requireUrl)
  if (urlErr) return urlErr
  if (
    !Number.isInteger(draft.connect_timeout) ||
    draft.connect_timeout < 3 ||
    draft.connect_timeout > 30
  )
    return '连接超时应为 3–30 之间的整数秒。'
  if (
    !Number.isInteger(draft.fetch_timeout) ||
    draft.fetch_timeout < 10 ||
    draft.fetch_timeout > 120
  )
    return '采集总超时应为 10–120 之间的整数秒。'
  if (draft.connect_timeout > draft.fetch_timeout) return '连接超时不能大于采集总超时。'
  if (
    !Number.isInteger(draft.max_concurrency) ||
    draft.max_concurrency < 1 ||
    draft.max_concurrency > 10
  )
    return '最大任务并发应为 1–10 之间的整数。'
  return ''
}

function validateFlare(draft: FlareDraft, requireUrl = draft.enabled): string {
  const urlErr = validateServiceUrl(draft.url, 'FlareSolverr 服务地址', requireUrl)
  if (urlErr) return urlErr
  if (
    !Number.isInteger(draft.fetch_timeout) ||
    draft.fetch_timeout < 10 ||
    draft.fetch_timeout > 120
  )
    return '采集总超时应为 10–120 之间的整数秒。'
  return ''
}

function disableConfirmBody(name: string, refs: EngineReference[]): string {
  const list = refs.map(formatReference).join('、')
  return (
    `以下监控配置正在使用 ${name}：${list}。` +
    '禁用后不会自动更改网站或热榜引擎设置，受影响的采集任务将停止执行，直到重新启用引擎或手动切换引擎。'
  )
}

async function persistCloak(confirmDisable = false) {
  if (cloakBusy.value || !cloakSaved.value) return
  cloakBusy.value = true
  cloakError.value = ''
  cloakReloadable.value = false
  cloakDone.value = false
  try {
    const res = await request<CollectorSaveResponse>('manage/collectors/cloakbrowser', 'PUT', {
      enabled: cloakDraft.enabled,
      config: {
        cdp_url: cloakDraft.cdp_url.trim(),
        geoip: cloakDraft.geoip,
        connect_timeout: cloakDraft.connect_timeout,
        fetch_timeout: cloakDraft.fetch_timeout,
        max_concurrency: cloakDraft.max_concurrency,
      },
      revision: cloakSaved.value.revision,
      confirm_disable: confirmDisable,
    })
    if (active) {
      replaceEngine(res.engine, res.components)
      cloakLiveCheck.value = null
      cloakDone.value = true
      await refresh().catch(() => {})
    }
  } catch (e: any) {
    if (!active) return
    if (e.status === 409 && e.code === 'engine_in_use' && Array.isArray(e.references)) {
      confirmAction(
        '确认禁用外置 CloakBrowser？',
        disableConfirmBody('外置 CloakBrowser', e.references),
        () => void persistCloak(true),
        '确认禁用',
        '取消',
      )
      return
    }
    cloakError.value = e.message || '保存失败，请检查配置后重试。'
    cloakReloadable.value = e.status === 409
  } finally {
    if (active) cloakBusy.value = false
  }
}

function saveCloak() {
  if (cloakBusy.value || !cloakSaved.value || !cloakDirty.value) return
  const err = validateCloak(cloakDraft)
  if (err) {
    cloakError.value = err
    return
  }
  if (cloakSaved.value.enabled && !cloakDraft.enabled && cloakSaved.value.references.length) {
    confirmAction(
      '确认禁用外置 CloakBrowser？',
      disableConfirmBody('外置 CloakBrowser', cloakSaved.value.references),
      () => void persistCloak(true),
      '确认禁用',
      '取消',
    )
    return
  }
  void persistCloak(false)
}

async function testCloak() {
  if (cloakTesting.value || cloakBusy.value) return
  const err = validateCloak(cloakDraft, true)
  if (err) {
    cloakError.value = err
    return
  }
  cloakTesting.value = true
  cloakError.value = ''
  try {
    const res = await request<CollectorTestResponse>(
      'manage/collectors/cloakbrowser/test',
      'POST',
      {
        config: {
          cdp_url: cloakDraft.cdp_url.trim(),
          geoip: cloakDraft.geoip,
          connect_timeout: cloakDraft.connect_timeout,
          fetch_timeout: cloakDraft.fetch_timeout,
          max_concurrency: cloakDraft.max_concurrency,
        },
      },
    )
    if (!active) return
    if (res.persisted && res.engine) {
      replaceEngine(res.engine, res.components)
      cloakLiveCheck.value = null
    } else {
      cloakLiveCheck.value = { result: res.result, persisted: false }
    }
  } catch (e: any) {
    if (active) cloakError.value = e.message || '连接测试失败，请稍后重试。'
  } finally {
    if (active) cloakTesting.value = false
  }
}

async function persistFlare(confirmDisable = false) {
  if (flareBusy.value || !flareSaved.value) return
  flareBusy.value = true
  flareError.value = ''
  flareReloadable.value = false
  flareDone.value = false
  try {
    const res = await request<CollectorSaveResponse>('manage/collectors/flaresolverr', 'PUT', {
      enabled: flareDraft.enabled,
      config: {
        url: flareDraft.url.trim(),
        fetch_timeout: flareDraft.fetch_timeout,
      },
      revision: flareSaved.value.revision,
      confirm_disable: confirmDisable,
    })
    if (active) {
      replaceEngine(res.engine, res.components)
      flareLiveCheck.value = null
      flareDone.value = true
      await refresh().catch(() => {})
    }
  } catch (e: any) {
    if (!active) return
    if (e.status === 409 && e.code === 'engine_in_use' && Array.isArray(e.references)) {
      confirmAction(
        '确认禁用外置 FlareSolverr？',
        disableConfirmBody('外置 FlareSolverr', e.references),
        () => void persistFlare(true),
        '确认禁用',
        '取消',
      )
      return
    }
    flareError.value = e.message || '保存失败，请检查配置后重试。'
    flareReloadable.value = e.status === 409
  } finally {
    if (active) flareBusy.value = false
  }
}

function saveFlare() {
  if (flareBusy.value || !flareSaved.value || !flareDirty.value) return
  const err = validateFlare(flareDraft)
  if (err) {
    flareError.value = err
    return
  }
  if (flareSaved.value.enabled && !flareDraft.enabled && flareSaved.value.references.length) {
    confirmAction(
      '确认禁用外置 FlareSolverr？',
      disableConfirmBody('外置 FlareSolverr', flareSaved.value.references),
      () => void persistFlare(true),
      '确认禁用',
      '取消',
    )
    return
  }
  void persistFlare(false)
}

async function testFlare() {
  if (flareTesting.value || flareBusy.value) return
  const err = validateFlare(flareDraft, true)
  if (err) {
    flareError.value = err
    return
  }
  flareTesting.value = true
  flareError.value = ''
  try {
    const res = await request<CollectorTestResponse>(
      'manage/collectors/flaresolverr/test',
      'POST',
      {
        config: {
          url: flareDraft.url.trim(),
          fetch_timeout: flareDraft.fetch_timeout,
        },
      },
    )
    if (!active) return
    if (res.persisted && res.engine) {
      replaceEngine(res.engine, res.components)
      flareLiveCheck.value = null
    } else {
      flareLiveCheck.value = { result: res.result, persisted: false }
    }
  } catch (e: any) {
    if (active) flareError.value = e.message || '连接测试失败，请稍后重试。'
  } finally {
    if (active) flareTesting.value = false
  }
}

const cloakDisplayCheck = computed(
  () => cloakLiveCheck.value?.result ?? cloakSaved.value?.last_check ?? null,
)
const flareDisplayCheck = computed(
  () => flareLiveCheck.value?.result ?? flareSaved.value?.last_check ?? null,
)

function statusBadgeClass(item: CollectorEngineItem | undefined): string {
  if (!item) return 'neutral'
  return item.available ? 'green' : item.enabled ? 'amber' : 'neutral'
}

function refsSummary(refs: EngineReference[] | undefined): string {
  if (!refs?.length) return '暂无网站引用'
  return refs.map(formatReference).join('、')
}

await untilShown(load())
</script>
<template>
  <ReadRegion
    :loading="loading && !engines.length"
    :error="loadError"
    :has-data="!!engines.length"
    :min-height="360"
    @retry="load"
  >
    <div v-if="engines.length" class="settings-stack">
      <section class="panel settings-card" aria-labelledby="collector-httpx-title">
        <div class="panel-heading collector-heading">
          <div>
            <h2 id="collector-httpx-title">原生 HTTPX</h2>
            <p>内置默认采集引擎，始终可用，无需部署外部服务</p>
          </div>
          <span class="small-badge green">内置可用</span>
        </div>
        <div class="form-content collector-body">
          <dl class="collector-facts">
            <div>
              <dt>支持协议与格式</dt>
              <dd>HTTP/2 · RSS / JSON</dd>
            </div>
            <div>
              <dt>HTTPX 版本</dt>
              <dd>{{ components?.httpx.version || '未知' }}</dd>
            </div>
            <div>
              <dt>当前引用</dt>
              <dd>{{ refsSummary(httpxEngine?.references) }}</dd>
            </div>
          </dl>
        </div>
      </section>

      <section
        v-if="cloakSaved"
        class="panel settings-card"
        aria-labelledby="collector-cloakbrowser-title"
      >
        <div class="panel-heading collector-heading">
          <div>
            <div class="collector-title-row">
              <h2 id="collector-cloakbrowser-title">外置 CloakBrowser（CDP）</h2>
              <span class="small-badge" :class="statusBadgeClass(cloakSaved)">{{
                engineStatusText(cloakSaved.status_code)
              }}</span>
            </div>
            <p>通过 Playwright Async API 连接独立部署的官方 cloakserve 服务</p>
          </div>
          <Toggle
            v-model="cloakDraft.enabled"
            label="启用外置 CloakBrowser 引擎"
            :disabled="cloakBusy"
          />
        </div>
        <FormFeedback :error="cloakError" :retryable="cloakReloadable" @retry="reloadAll" />
        <form class="form-content form-stack" novalidate @submit.prevent="saveCloak">
          <dl class="collector-facts">
            <div>
              <dt>Playwright 客户端</dt>
              <dd>{{ components?.playwright.version || '未知' }}</dd>
            </div>
            <div>
              <dt>服务版本</dt>
              <dd>
                {{
                  cloakDisplayCheck?.service_version ||
                  components?.cloakbrowser.service_version ||
                  '未检测'
                }}
              </dd>
            </div>
            <div>
              <dt>Chromium 内核</dt>
              <dd>
                {{
                  cloakDisplayCheck?.browser_version ||
                  components?.cloakbrowser.chromium_version ||
                  '未检测'
                }}
              </dd>
            </div>
          </dl>

          <fieldset class="plain-fieldset form-stack" :disabled="cloakBusy">
            <div class="form-stack">
              <label for="cloak-cdp-url">CDP 服务地址</label>
              <input
                id="cloak-cdp-url"
                v-model="cloakDraft.cdp_url"
                class="text-input"
                type="url"
                inputmode="url"
                placeholder="http://cloakbrowser:9222"
                maxlength="256"
              />
              <p class="small-note">
                填写外置 cloakserve 基础地址（支持 http/https），不要附带查询参数或凭据。
              </p>
            </div>

            <div class="collector-toggle-row">
              <div>
                <label for="cloak-geoip-toggle">GeoIP 地区配置</label>
                <p class="small-note">
                  按官方协议通过
                  <code>/json/version?geoip=true</code>
                  传递。仅在共享浏览器首次启动时生效；若外部服务已有运行中的共享浏览器，需等待空闲回收或重启后再测确认。
                </p>
              </div>
              <Toggle
                id="cloak-geoip-toggle"
                v-model="cloakDraft.geoip"
                label="启用 CloakBrowser GeoIP 地区配置"
                :disabled="cloakBusy"
              />
            </div>

            <div class="collector-params-grid">
              <div class="form-stack">
                <label for="cloak-connect-timeout">连接超时</label>
                <div class="unit-input">
                  <input
                    id="cloak-connect-timeout"
                    v-model.number="cloakDraft.connect_timeout"
                    class="text-input"
                    type="number"
                    min="3"
                    max="30"
                    step="1"
                  /><span>秒</span>
                </div>
                <p class="small-note">3–30 秒，默认 10 秒，不得超过采集总超时。</p>
              </div>

              <div class="form-stack">
                <label for="cloak-fetch-timeout">采集总超时</label>
                <div class="unit-input">
                  <input
                    id="cloak-fetch-timeout"
                    v-model.number="cloakDraft.fetch_timeout"
                    class="text-input"
                    type="number"
                    min="10"
                    max="120"
                    step="1"
                  /><span>秒</span>
                </div>
                <p class="small-note">10–120 秒，默认 60 秒，统一覆盖排队、连接与页面读取。</p>
              </div>

              <div class="form-stack">
                <label for="cloak-max-concurrency">最大任务并发</label>
                <div class="unit-input">
                  <input
                    id="cloak-max-concurrency"
                    v-model.number="cloakDraft.max_concurrency"
                    class="text-input"
                    type="number"
                    min="1"
                    max="10"
                    step="1"
                  /><span>个</span>
                </div>
                <p class="small-note">
                  1–10，默认 1。仅限制 SeekBell 浏览器采集并发，不等同于外部 Chromium
                  进程数或授权名额；提高属于高级配置。
                </p>
              </div>
            </div>
          </fieldset>

          <div class="collector-actions-row">
            <button
              type="button"
              class="button"
              :disabled="cloakTesting || cloakBusy"
              :aria-busy="cloakTesting"
              @click="testCloak"
            >
              <Icon name="refresh" :size="14" />{{ cloakTesting ? '测试中…' : '测试连接' }}
            </button>
            <span class="small-note">
              新帖采集、社区热榜与手动测试共享上述并发限制，不会关闭外部共享浏览器。
            </span>
          </div>

          <div
            v-if="cloakDisplayCheck"
            class="collector-check-box"
            :class="{
              ok:
                cloakDisplayCheck.status === 'ok' && cloakDisplayCheck.geoip_status !== 'mismatch',
              warn:
                cloakDisplayCheck.status === 'ok' &&
                (cloakDisplayCheck.geoip_status === 'mismatch' || cloakDisplayCheck.config_changed),
              fail: cloakDisplayCheck.status !== 'ok',
            }"
            role="status"
          >
            <div class="collector-check-head">
              <strong>
                {{
                  cloakDisplayCheck.status === 'ok'
                    ? 'CloakBrowser 连接正常'
                    : 'CloakBrowser 连接测试失败'
                }}
              </strong>
              <span v-if="cloakDisplayCheck.duration_ms != null" class="small-note">
                耗时 {{ formatDuration(cloakDisplayCheck.duration_ms) }}
              </span>
              <span v-if="cloakDisplayCheck.checked_at" class="small-note">
                {{ stamp(cloakDisplayCheck.checked_at) }}
              </span>
            </div>
            <p v-if="cloakDisplayCheck.status !== 'ok'" class="collector-check-line">
              {{ engineErrorText(cloakDisplayCheck.error_code) }}
              <code v-if="cloakDisplayCheck.error_code" class="collector-code">{{
                cloakDisplayCheck.error_code
              }}</code>
            </p>
            <p v-else class="collector-check-line">
              GeoIP 状态：<strong>{{ geoipStatusLabel(cloakDisplayCheck.geoip_status) }}</strong>
              <template v-if="cloakDisplayCheck.actual_timezone">
                · 时区 {{ cloakDisplayCheck.actual_timezone }}
              </template>
              <template v-if="cloakDisplayCheck.actual_locale">
                · 语言 {{ cloakDisplayCheck.actual_locale }}
              </template>
              <template v-if="cloakDisplayCheck.idle_timeout != null">
                · 空闲回收 {{ Math.round(cloakDisplayCheck.idle_timeout) }} 秒
              </template>
            </p>
            <p v-if="cloakDisplayCheck.geoip_status === 'mismatch'" class="collector-check-warn">
              共享浏览器已在运行且实际地区配置与当前选项不一致，保存不代表已生效；请待外部服务空闲回收或重启后再测试确认。
            </p>
            <p v-else-if="cloakDisplayCheck.geoip_status === 'unverified'" class="small-note">
              未能确认 GeoIP 是否实际生效（共享浏览器可能此前已在运行，或服务端未返回明确 GeoIP
              标记），请结合上方实际时区/语言或在空闲回收后重测。
            </p>
            <p v-if="cloakDisplayCheck.config_changed" class="collector-check-warn">
              服务地址或 GeoIP 选项在最近一次测试后已变更，请重新测试确认实际生效状态。
            </p>
            <p v-if="cloakLiveCheck && !cloakLiveCheck.persisted" class="small-note">
              {{
                cloakDirty
                  ? '当前显示的是未保存草稿的实时测试结果，点击下方保存按钮后才会更新配置。'
                  : '检测期间已保存配置发生变化，本次测试结果未写回历史记录，请刷新后重测。'
              }}
            </p>
          </div>

          <p v-if="cloakSaved.references.length" class="small-note collector-refs">
            当前引用：{{ refsSummary(cloakSaved.references) }}
          </p>

          <SettingsSaveBar
            :dirty="cloakDirty"
            :busy="cloakBusy"
            :done="cloakDone"
            label="保存 CloakBrowser 配置"
            done-text="CloakBrowser 配置已保存"
            @discard="discardCloak"
          />
        </form>
      </section>

      <section
        v-if="flareSaved"
        class="panel settings-card"
        aria-labelledby="collector-flaresolverr-title"
      >
        <div class="panel-heading collector-heading">
          <div>
            <div class="collector-title-row">
              <h2 id="collector-flaresolverr-title">外置 FlareSolverr</h2>
              <span class="small-badge" :class="statusBadgeClass(flareSaved)">{{
                engineStatusText(flareSaved.status_code)
              }}</span>
            </div>
            <p>通过官方 HTTP API（/v1）调用独立部署的 FlareSolverr 服务</p>
          </div>
          <Toggle
            v-model="flareDraft.enabled"
            label="启用外置 FlareSolverr 引擎"
            :disabled="flareBusy"
          />
        </div>
        <FormFeedback :error="flareError" :retryable="flareReloadable" @retry="reloadAll" />
        <form class="form-content form-stack" novalidate @submit.prevent="saveFlare">
          <dl class="collector-facts">
            <div>
              <dt>HTTP 客户端</dt>
              <dd>HTTPX {{ components?.httpx.version || '未知' }}</dd>
            </div>
            <div>
              <dt>FlareSolverr 版本</dt>
              <dd>
                {{
                  flareDisplayCheck?.service_version ||
                  components?.flaresolverr.service_version ||
                  '未检测'
                }}
              </dd>
            </div>
            <div>
              <dt>当前引用</dt>
              <dd>{{ refsSummary(flareSaved.references) }}</dd>
            </div>
          </dl>

          <fieldset class="plain-fieldset form-stack" :disabled="flareBusy">
            <div class="general-fields-grid">
              <div class="form-stack">
                <label for="flare-url">服务地址</label>
                <input
                  id="flare-url"
                  v-model="flareDraft.url"
                  class="text-input"
                  type="url"
                  inputmode="url"
                  placeholder="http://flaresolverr:8191"
                  maxlength="256"
                />
                <p class="small-note">
                  填写服务基础地址，SeekBell 自动访问 <code>/</code> 与 <code>/v1</code>（填写
                  <code>/v1</code> 后缀会自动规范化）。
                </p>
              </div>
              <div class="form-stack">
                <label for="flare-fetch-timeout">采集总超时</label>
                <div class="unit-input">
                  <input
                    id="flare-fetch-timeout"
                    v-model.number="flareDraft.fetch_timeout"
                    class="text-input"
                    type="number"
                    min="10"
                    max="120"
                    step="1"
                  /><span>秒</span>
                </div>
                <p class="small-note">
                  10–120 秒，默认 60 秒，同时传递为 <code>maxTimeout</code>。
                </p>
              </div>
            </div>
          </fieldset>

          <div class="collector-actions-row">
            <button
              type="button"
              class="button"
              :disabled="flareTesting || flareBusy"
              :aria-busy="flareTesting"
              @click="testFlare"
            >
              <Icon name="refresh" :size="14" />{{ flareTesting ? '测试中…' : '测试连接' }}
            </button>
            <span class="small-note">
              使用官方轻量状态接口检查服务与版本，不会提前触发目标网站访问。
            </span>
          </div>

          <div
            v-if="flareDisplayCheck"
            class="collector-check-box"
            :class="{
              ok: flareDisplayCheck.status === 'ok' && !flareDisplayCheck.config_changed,
              warn: flareDisplayCheck.status === 'ok' && flareDisplayCheck.config_changed,
              fail: flareDisplayCheck.status !== 'ok',
            }"
            role="status"
          >
            <div class="collector-check-head">
              <strong>
                {{
                  flareDisplayCheck.status === 'ok'
                    ? 'FlareSolverr 连接正常'
                    : 'FlareSolverr 连接测试失败'
                }}
              </strong>
              <span v-if="flareDisplayCheck.duration_ms != null" class="small-note">
                耗时 {{ formatDuration(flareDisplayCheck.duration_ms) }}
              </span>
              <span v-if="flareDisplayCheck.checked_at" class="small-note">
                {{ stamp(flareDisplayCheck.checked_at) }}
              </span>
            </div>
            <p v-if="flareDisplayCheck.status !== 'ok'" class="collector-check-line">
              {{ engineErrorText(flareDisplayCheck.error_code) }}
              <code v-if="flareDisplayCheck.error_code" class="collector-code">{{
                flareDisplayCheck.error_code
              }}</code>
            </p>
            <p v-else class="collector-check-line">
              服务版本：<strong>{{ flareDisplayCheck.service_version || '未返回' }}</strong>
            </p>
            <p v-if="flareDisplayCheck.config_changed" class="collector-check-warn">
              服务地址在最近一次测试后已变更，请重新测试确认连通性。
            </p>
            <p v-if="flareLiveCheck && !flareLiveCheck.persisted" class="small-note">
              {{
                flareDirty
                  ? '当前显示的是未保存草稿的实时测试结果，点击下方保存按钮后才会更新配置。'
                  : '检测期间已保存配置发生变化，本次测试结果未写回历史记录，请刷新后重测。'
              }}
            </p>
          </div>

          <SettingsSaveBar
            :dirty="flareDirty"
            :busy="flareBusy"
            :done="flareDone"
            label="保存 FlareSolverr 配置"
            done-text="FlareSolverr 配置已保存"
            @discard="discardFlare"
          />
        </form>
      </section>
    </div>
  </ReadRegion>
</template>
<style scoped>
.collector-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
}
.collector-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.collector-body {
  padding-top: 14px;
}
.collector-facts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 12px 18px;
  margin: 0;
  padding: 12px 14px;
  background: #fdfbf8;
  border: 1px solid #ede3d8;
  border-radius: 10px;
}
.collector-facts dt {
  font-size: 12px;
  color: #6b7280;
}
.collector-facts dd {
  margin: 2px 0 0;
  font-size: 13px;
  font-weight: 600;
  color: var(--ink);
  overflow-wrap: anywhere;
}
.collector-toggle-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: 10px;
  background: #fff;
}
.collector-toggle-row label {
  font-weight: 600;
  font-size: 13px;
}
.collector-toggle-row .small-note {
  margin: 4px 0 0;
}
.collector-params-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 14px 16px;
}
.collector-actions-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 14px;
}
.collector-actions-row .small-note {
  margin: 0;
}
.collector-check-box {
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: #fdfbf8;
  display: grid;
  gap: 6px;
}
.collector-check-box.ok {
  border-color: #cbe3d4;
  background: #f5fbf7;
}
.collector-check-box.warn {
  border-color: #ecd7ad;
  background: #fdf9ef;
}
.collector-check-box.fail {
  border-color: #efc9d0;
  background: #fdf5f6;
}
.collector-check-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}
.collector-check-head .small-note {
  margin: 0;
}
.collector-check-line {
  margin: 0;
  font-size: 13px;
  color: var(--ink);
  overflow-wrap: anywhere;
}
.collector-check-warn {
  margin: 0;
  font-size: 12px;
  color: #8a5a0b;
}
.collector-code {
  margin-left: 6px;
  padding: 1px 6px;
  border-radius: 5px;
  background: #f3eee8;
  font-size: 12px;
}
.collector-refs {
  margin: 0;
}
@media (max-width: 600px) {
  .collector-heading,
  .collector-toggle-row {
    flex-direction: column;
    align-items: flex-start;
  }
}
</style>
