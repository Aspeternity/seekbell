<script setup lang="ts">
import AppSelect from '../components/AppSelect.vue'
import { computed, ref, watch } from 'vue'
import Icon from '../components/Icon.vue'
import {
  state,
  formatTime,
  channelMeta,
  acknowledgeDelivery,
  acknowledgeAllFailedDeliveries,
  notify,
} from '../store'
import {
  historyGet,
  useRemote,
  deliveryLabels,
  resultLabels,
  kindLabels,
  resultClass,
} from '../history'
import type { DeliveryRecord, DeliveryDetail, TestRecord } from '../history'
import Pagination from '../components/Pagination.vue'
import DateFilter from '../components/DateFilter.vue'
import type { HistoryDateRange } from '../dateRange'
import {
  recordListKey,
  loadRecordList,
  recordOptionsKey,
  loadRecordOptions,
} from '../recordQueries'
import ReadRegion from '../components/ReadRegion.vue'
const props = withDefaults(
  defineProps<{
    tab?: string
    recordId?: string
    prepared?: boolean
    initialTarget?: string
    initialStatus?: string
  }>(),
  { tab: 'deliveries' },
)
const emit = defineEmits<{ navigate: [path: string] }>()
const allowedInitialStatuses = new Set([
  'all',
  'attention',
  'pending',
  'retry',
  'leased',
  'sent',
  'failed',
  'cancelled',
])
const q = ref(''),
  status = ref(
    props.tab === 'deliveries' &&
      props.initialStatus &&
      allowedInitialStatuses.has(props.initialStatus)
      ? props.initialStatus
      : 'all',
  ),
  target = ref(props.initialTarget || ''),
  dateRange = ref<HistoryDateRange>(null),
  uncertain = ref('all'),
  page = ref(1)
const attemptPage = ref(1),
  taskPage = ref(1)
const acknowledging = ref(new Set<string>())
const acknowledgingAll = ref(false)
watch([q, status, target, dateRange, uncertain], () => (page.value = 1), { flush: 'sync' })
const filters = () => ({
  q: q.value,
  status: status.value,
  target: target.value,
  dateRange: dateRange.value,
  uncertain: uncertain.value,
  page: page.value,
  timezone: state.settings.timezone,
})
const options = useRemote(loadRecordOptions, () => [], {
  cacheKey: () => recordOptionsKey,
  prepared: props.prepared,
})
const listing = useRemote(
  () => (props.recordId ? Promise.resolve(undefined) : loadRecordList(props.tab, filters())),
  () => [
    props.recordId,
    props.tab,
    q.value,
    status.value,
    target.value,
    dateRange.value,
    uncertain.value,
    page.value,
    state.settings.timezone,
  ],
  {
    cacheKey: () => (props.recordId ? undefined : recordListKey(props.tab, filters())),
    debounce: () => q.value,
    keepPrevious: true,
    scope: () => props.tab,
    prepared: props.prepared,
  },
)
const detail = useRemote(
  () =>
    props.recordId && props.tab === 'deliveries'
      ? historyGet<DeliveryDetail>('deliveries/' + props.recordId, {
          attempt_page: attemptPage.value,
          task_page: taskPage.value,
        })
      : Promise.resolve(undefined),
  () => [props.recordId, props.tab, attemptPage.value, taskPage.value],
  {
    cacheKey: () =>
      props.recordId
        ? JSON.stringify(['record:delivery', props.recordId, attemptPage.value, taskPage.value])
        : undefined,
  },
)
const testDetail = useRemote(
  () =>
    props.recordId && props.tab !== 'deliveries'
      ? historyGet<TestRecord>(props.tab + '/' + props.recordId)
      : Promise.resolve(undefined),
  () => [props.recordId, props.tab],
  {
    cacheKey: () =>
      props.recordId ? JSON.stringify(['record:detail', props.tab, props.recordId]) : undefined,
  },
)
const detailRead = computed(() => (props.tab === 'deliveries' ? detail : testDetail))
const unackedFailed = computed(() =>
  props.tab === 'deliveries' ? (listing.data.value?.unacknowledged_failed ?? 0) : 0,
)
const time = (at: number | null | undefined) =>
  at == null ? '未记录' : formatTime(new Date(at * 1000).toISOString())
const value = (row: DeliveryRecord | TestRecord) => ('status' in row ? row.status : row.result)
const label = (row: DeliveryRecord | TestRecord) =>
  'status' in row ? deliveryLabels[row.status] : resultLabels[row.result] || '历史结果未记录'
const title = (row: DeliveryRecord | TestRecord) =>
  'title' in row ? row.title : row.target_name + ' · 目标测试'
const created = (row: DeliveryRecord | TestRecord) =>
  'created_at' in row ? row.created_at : row.started_at
const channelStyle = (kind: string) =>
  channelMeta[kind as keyof typeof channelMeta] || { icon: 'send', color: 'blue' }

const autoAcked = new Set<string>()
async function markAcknowledged(id: string, options: { silent?: boolean } = {}) {
  const silent = !!options.silent
  if (acknowledging.value.has(id)) return
  const next = new Set(acknowledging.value)
  next.add(id)
  acknowledging.value = next
  try {
    const res = await acknowledgeDelivery(id)
    if (!silent && res.acknowledged) notify('已标记为已知晓。')
  } catch (error) {
    if (!silent) notify((error as Error).message)
  } finally {
    const cleaned = new Set(acknowledging.value)
    cleaned.delete(id)
    acknowledging.value = cleaned
  }
}

async function markAllAcknowledged() {
  if (acknowledgingAll.value) return
  acknowledgingAll.value = true
  try {
    const res = await acknowledgeAllFailedDeliveries()
    notify(
      res.acknowledged
        ? `已将 ${res.acknowledged} 条失败投递标为已知晓。`
        : '当前没有待关注的失败投递。',
    )
  } catch (error) {
    notify((error as Error).message)
  } finally {
    acknowledgingAll.value = false
  }
}

function maybeAckOnInspect(record: DeliveryRecord | TestRecord) {
  if ('status' in record && record.status === 'failed' && record.needs_attention) {
    void markAcknowledged(record.id, { silent: true })
  }
}

// Viewing a failed delivery detail counts as acknowledging it automatically.
watch(
  () => detail.data.value,
  (row) => {
    if (
      row &&
      row.status === 'failed' &&
      row.needs_attention &&
      !row.acknowledged_at &&
      !autoAcked.has(row.id)
    ) {
      autoAcked.add(row.id)
      void acknowledgeDelivery(row.id).catch(() => {})
    }
  },
  { immediate: true },
)

function clear() {
  q.value = ''
  status.value = 'all'
  target.value = ''
  dateRange.value = null
  uncertain.value = 'all'
}
</script>
<template>
  <template v-if="recordId">
    <button class="back-link" @click="emit('navigate', '/operations/' + tab)">
      <Icon name="back" :size="17" />返回{{ tab === 'tests' ? '测试记录' : '投递记录' }}
    </button>
    <ReadRegion
      :loading="detailRead.loading.value"
      :error="detailRead.error.value"
      :has-data="!!detailRead.data.value"
      :stale="detailRead.stale.value"
      :min-height="360"
      @retry="detailRead.reload"
    >
      <template v-if="tab !== 'deliveries'">
        <template v-if="testDetail.data.value">
          <section class="page-heading">
            <div>
              <p class="eyebrow">EVERY DELIVERY, ACCOUNTED FOR</p>
              <h1 tabindex="-1">目标测试详情</h1>
              <p class="subtitle">
                {{ testDetail.data.value.target_name }} ·
                {{ time(testDetail.data.value.started_at) }}
              </p>
            </div>
            <button class="text-link" @click="testDetail.reload">刷新记录</button>
          </section>
          <div class="detail-layout">
            <section class="panel reading-panel">
              <span class="result-pill" :class="resultClass(testDetail.data.value.result)">{{
                resultLabels[testDetail.data.value.result] || '历史结果未记录'
              }}</span>
              <dl class="detail-grid">
                <div>
                  <dt>通知目标</dt>
                  <dd>{{ testDetail.data.value.target_name }}</dd>
                </div>
                <div>
                  <dt>渠道</dt>
                  <dd>{{ kindLabels[testDetail.data.value.kind] || '历史渠道' }}</dd>
                </div>
                <div>
                  <dt>开始时间</dt>
                  <dd>{{ time(testDetail.data.value.started_at) }}</dd>
                </div>
                <div>
                  <dt>完成时间</dt>
                  <dd>{{ time(testDetail.data.value.finished_at) }}</dd>
                </div>
                <div>
                  <dt>错误代码</dt>
                  <dd>{{ testDetail.data.value.error_code || '无' }}</dd>
                </div>
                <div class="wide">
                  <dt>操作标识</dt>
                  <dd class="mono">{{ testDetail.data.value.id }}</dd>
                </div>
              </dl>
              <p class="small-note">
                独立目标测试不计入帖子自动投递账本。此页面只读取已保存结果，不运行测试。
              </p>
              <p
                v-if="
                  testDetail.data.value.finished_at === null ||
                  testDetail.data.value.result === 'unknown'
                "
                class="warning-note"
              >
                尝试尚未结束或结果未知，接收端可能已经收到；不会自动重试，请刷新记录查看。
              </p>
              <p
                v-if="
                  testDetail.data.value.kind === 'smtp' &&
                  testDetail.data.value.result === 'success'
                "
                class="small-note"
              >
                SMTP 成功只表示服务器接受，不保证进入收件箱。
              </p>
            </section>
            <aside class="panel support-panel">
              <h2><Icon name="clock" :size="18" />投递过程</h2>
              <ol class="delivery-timeline">
                <li>
                  <strong>建立操作记录</strong>
                  <p>{{ time(testDetail.data.value.started_at) }}</p>
                </li>
                <li>
                  <strong>{{
                    resultLabels[testDetail.data.value.result] || '尝试尚未结束'
                  }}</strong>
                  <p>{{ time(testDetail.data.value.finished_at) }}</p>
                </li>
              </ol>
              <p class="small-note">
                独立测试单独留存，不进入自动去重账本；结果未知时接收端可能已经收到。
              </p>
            </aside>
          </div>
        </template></template
      >
      <template v-else>
        <template v-if="detail.data.value">
          <section class="page-heading">
            <div>
              <p class="eyebrow">EVERY DELIVERY, ACCOUNTED FOR</p>
              <h1 tabindex="-1">投递详情</h1>
              <p class="subtitle">自动投递意图 · {{ time(detail.data.value.created_at) }}</p>
            </div>
            <a
              v-if="detail.data.value.post.original_url"
              class="button primary"
              :href="detail.data.value.post.original_url"
              target="_blank"
              rel="noopener noreferrer"
              >打开原帖 ↗</a
            >
          </section>
          <div class="detail-layout">
            <div class="side-stack">
              <section class="panel reading-panel">
                <span class="result-pill" :class="resultClass(detail.data.value.status)">{{
                  detail.data.value.kind === 'smtp' && detail.data.value.status === 'sent'
                    ? '服务器已接受'
                    : deliveryLabels[detail.data.value.status]
                }}</span>
                <p v-if="detail.data.value.uncertain" class="warning-note">
                  曾有结果未知，接收端可能重复收到；后续成功不会抹去这项记录。
                </p>
                <h2 class="record-title">{{ detail.data.value.title }}</h2>
                <dl class="detail-grid">
                  <div>
                    <dt>通知目标快照</dt>
                    <dd>{{ detail.data.value.target_name }}</dd>
                  </div>
                  <div>
                    <dt>渠道</dt>
                    <dd>{{ kindLabels[detail.data.value.kind] || '历史渠道' }}</dd>
                  </div>
                  <div>
                    <dt>目标配置版本</dt>
                    <dd>{{ detail.data.value.target_revision ?? '旧记录未记录' }}</dd>
                  </div>
                  <div>
                    <dt>尝试次数</dt>
                    <dd>{{ detail.data.value.attempt_count }} 次</dd>
                  </div>
                  <div>
                    <dt>最后结果</dt>
                    <dd>
                      {{ resultLabels[detail.data.value.last_result || ''] || '尚无完成结果' }}
                    </dd>
                  </div>
                  <div>
                    <dt>错误代码</dt>
                    <dd>{{ detail.data.value.error_code || '无' }}</dd>
                  </div>
                  <div>
                    <dt>下次可处理时间</dt>
                    <dd>{{ time(detail.data.value.available_at) }}</dd>
                  </div>
                  <div>
                    <dt>渠道接受回执时间</dt>
                    <dd>{{ time(detail.data.value.receipt_at) }}</dd>
                  </div>
                  <div v-if="detail.data.value.acknowledged_at !== null">
                    <dt>已知晓时间</dt>
                    <dd>{{ time(detail.data.value.acknowledged_at) }}</dd>
                  </div>
                  <div class="wide">
                    <dt>事件标识</dt>
                    <dd class="mono">{{ detail.data.value.id }}</dd>
                  </div>
                </dl>
                <p v-if="detail.data.value.cancel_requested" class="info-note">
                  此事件已请求取消；在途请求的实际结果仍单独留证。
                </p>
                <button
                  v-if="detail.data.value.post_id"
                  class="button"
                  @click="emit('navigate', '/operations/content/' + detail.data.value.post_id)"
                >
                  查看关联内容<Icon name="arrow" :size="15" />
                </button>
                <p v-else class="small-note">原内容记录已清理，投递快照仍保留。</p>
                <div class="subtle-divider" />
                <h3 class="section-subtitle">消息内容快照</h3>
                <p class="article-summary">
                  {{
                    detail.data.value.post.summary === null
                      ? '摘要字段缺失'
                      : detail.data.value.post.summary || '摘要为空或旧记录未保留'
                  }}
                </p>
                <p class="small-note">
                  作者：{{ detail.data.value.post.author || '缺失' }} · 版块：{{
                    detail.data.value.post.category || '缺失'
                  }}
                </p>
                <a
                  v-if="detail.data.value.post.original_url"
                  class="button"
                  :href="detail.data.value.post.original_url"
                  target="_blank"
                  rel="noopener noreferrer"
                  >打开原帖 ↗</a
                >
                <h3 class="section-subtitle">消息任务快照</h3>
                <div
                  v-for="task in detail.data.value.tasks.items"
                  :key="task.id + task.version"
                  class="task-snap"
                >
                  <strong
                    >{{ task.name
                    }}<span v-if="task.deleted" class="small-badge neutral">已删除</span></strong
                  ><span>版本 {{ task.version }}</span>
                </div>
                <p v-if="!detail.data.value.tasks.total" class="small-note">无任务快照记录。</p>
                <Pagination
                  :page="taskPage"
                  :total="detail.data.value.tasks.total"
                  :page-size="detail.data.value.tasks.page_size"
                  label="关联任务"
                  @change="(v) => (taskPage = v)"
                />
              </section>
            </div>
            <aside class="panel support-panel">
              <h2><Icon name="clock" :size="18" />投递尝试</h2>
              <ol class="delivery-timeline">
                <li v-for="attempt in detail.data.value.attempts.items" :key="attempt.sequence">
                  <strong
                    >第 {{ attempt.sequence }} 次 ·
                    {{ resultLabels[attempt.result] || '历史结果未记录' }}</strong
                  >
                  <p>{{ time(attempt.started_at) }} → {{ time(attempt.finished_at) }}</p>
                  <p v-if="attempt.error_code">错误代码：{{ attempt.error_code }}</p>
                  <p v-if="attempt.late_result" class="warning-note">
                    迟到结果：{{ resultLabels[attempt.late_result] || '未记录' }} ·
                    {{ time(attempt.late_finished_at) }}
                  </p>
                </li>
              </ol>
              <p v-if="!detail.data.value.attempts.total" class="small-note">
                尚无实际发送尝试，等待/取消状态不等于已经发送。
              </p>
              <Pagination
                :page="attemptPage"
                :total="detail.data.value.attempts.total"
                :page-size="detail.data.value.attempts.page_size"
                label="投递尝试"
                @change="(v) => (attemptPage = v)"
              />
              <p class="small-note">
                显示数据库最后保存的状态。后台按有限退避处理自动投递；SMTP 成功仅表示服务器接受。
              </p>
            </aside>
          </div></template
        ></template
      ></ReadRegion
    >
  </template>
  <template v-else>
    <section class="panel">
      <div class="filter-toolbar">
        <label class="search-input grow"
          ><Icon name="search" :size="16" /><input
            v-model="q"
            aria-label="搜索投递记录"
            :placeholder="tab !== 'deliveries' ? '搜索历史目标名称…' : '搜索内容或历史目标名称…'"
            maxlength="200"
        /></label>
        <AppSelect
          v-model="status"
          class="record-result-filter"
          aria-label="投递状态筛选"
          :options="
            tab === 'deliveries'
              ? [
                  { value: 'all', label: '全部状态' },
                  { value: 'attention', label: '待关注' },
                  ...Object.entries(deliveryLabels).map(([value, label]) => ({ value, label })),
                ]
              : [
                  { value: 'all', label: '全部状态' },
                  ...Object.entries(resultLabels).map(([value, label]) => ({ value, label })),
                ]
          "
        />
        <AppSelect
          v-model="target"
          class="record-target-filter"
          aria-label="投递目标筛选"
          :options="[
            { value: '', label: '全部目标' },
            ...(options.data.value?.targets || []).map((item) => ({
              value: item.id,
              label: item.name,
            })),
          ]"
        />
        <AppSelect
          v-if="tab === 'deliveries'"
          v-model="uncertain"
          class="record-uncertainty-filter"
          aria-label="结果未知筛选"
          :options="[
            { value: 'all', label: '全部不确定性' },
            { value: 'true', label: '曾有结果未知' },
            { value: 'false', label: '未标记结果未知' },
          ]"
        />
        <DateFilter v-model="dateRange" label="记录日期" />
      </div>
      <div v-if="tab === 'deliveries' && unackedFailed > 0" class="attention-banner">
        <Icon name="alert" :size="16" />
        <span>
          近 7 天有 {{ unackedFailed }} 条失败投递待关注（打开详情或原帖将自动标为已知晓，超过 7
          天自动退出）。
        </span>
        <button
          type="button"
          class="button small"
          :disabled="acknowledgingAll"
          @click="markAllAcknowledged"
        >
          {{ acknowledgingAll ? '处理中…' : '全部标为已知晓' }}
        </button>
      </div>
      <ReadRegion
        :loading="listing.loading.value || options.loading.value"
        :error="[listing.error.value, options.error.value].filter(Boolean).join('；')"
        :has-data="!!listing.data.value"
        :stale="listing.stale.value"
        @retry="
          () => {
            listing.reload()
            options.reload()
          }
        "
      >
        <template v-if="listing.data.value">
          <article v-for="record in listing.data.value.items" :key="record.id" class="delivery-row">
            <span class="icon-tile" :class="channelStyle(record.kind).color"
              ><Icon :name="channelStyle(record.kind).icon" :size="18"
            /></span>
            <div class="management-copy">
              <button
                class="text-link task-title"
                @click="emit('navigate', '/operations/' + tab + '/' + record.id)"
              >
                {{ title(record) }}
              </button>
              <p>
                {{ record.target_name }} · {{ time(created(record)) }} ·
                {{ kindLabels[record.kind] || '历史渠道' }}
              </p>
              <p v-if="'uncertain' in record && record.uncertain" class="amber-text">
                曾有结果未知，可能重复
              </p>
              <p v-if="record.error_code">错误代码：{{ record.error_code }}</p>
            </div>
            <div class="delivery-row-actions">
              <a
                v-if="'original_url' in record && record.original_url"
                class="text-link delivery-inline-link"
                :href="record.original_url"
                target="_blank"
                rel="noopener noreferrer"
                @click="maybeAckOnInspect(record)"
                >原帖 ↗</a
              >
              <button
                v-if="'status' in record && record.status === 'failed' && record.needs_attention"
                type="button"
                class="button small"
                :disabled="acknowledging.has(record.id)"
                @click="markAcknowledged(record.id)"
              >
                {{ acknowledging.has(record.id) ? '处理中…' : '已知晓' }}
              </button>
              <span class="result-pill" :class="resultClass(value(record))">{{
                record.kind === 'smtp' && value(record) === 'sent' ? '服务器已接受' : label(record)
              }}</span>
              <button
                class="icon-button"
                :aria-label="'查看投递' + record.id"
                @click="emit('navigate', '/operations/' + tab + '/' + record.id)"
              >
                <Icon name="arrow" :size="17" />
              </button>
            </div>
          </article>
          <div v-if="!listing.data.value.total" class="empty-state">
            <Icon name="inbox" :size="32" />
            <h3>这里还没有记录</h3>
            <p>服务端尚无记录，或筛选条件未匹配。</p>
            <button class="button" @click="clear">清除筛选</button>
          </div>
          <Pagination
            :page="page"
            :total="listing.data.value.total"
            :page-size="listing.data.value.page_size"
            label="投递记录"
            @change="(v) => (page = v)"
          />
        </template>
      </ReadRegion></section
  ></template>
</template>
<style scoped>
.attention-banner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
  padding: 10px 18px;
  border-bottom: 1px solid var(--border);
  background: #fdf7ec;
  color: #8a5a0b;
  font-size: 13px;
}
.attention-banner span {
  flex: 1 1 240px;
}
.delivery-row-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}
.delivery-inline-link {
  font-size: 13px;
  white-space: nowrap;
}
</style>
