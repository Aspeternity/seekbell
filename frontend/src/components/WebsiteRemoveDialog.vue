<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { formatTime, getWebsiteRemovePreview, removeWebsite } from '../store'
import type { WebsiteRemovePreview } from '../shared'
import Icon from './Icon.vue'

const props = defineProps<{ websiteId: string; name: string }>()
const emit = defineEmits<{ close: []; removed: [] }>()

const dialog = ref<HTMLDialogElement>()
const preview = ref<WebsiteRemovePreview>()
const loading = ref(true)
const busy = ref(false)
const error = ref('')
const mode = ref<'keep_data' | 'delete_data'>('keep_data')
const confirmedPurge = ref(false)
let opener: HTMLElement | null = null

const countRows = computed(() => {
  const c = preview.value?.counts
  if (!c) return []
  return [
    { label: '已采集帖子', count: c.posts },
    { label: '来源内容条目', count: c.source_items },
    { label: '关键词命中记录', count: c.rule_hits },
    { label: '任务匹配评估记录', count: c.task_evaluations },
    { label: '通知队列与投递记录', count: c.outbox },
    { label: '手动重发记录', count: c.manual_deliveries },
    { label: '采集运行与诊断记录', count: c.source_runs },
    { label: '连接测试记录', count: c.probes },
    { label: '系统故障历史事件', count: c.system_events },
    { label: '社区热榜缓存', count: c.hotlist_snapshots },
    { label: '去重账本与已投递凭证', count: c.seen_posts + c.delivered_posts },
  ]
})

const canSubmit = computed(() => {
  if (busy.value || loading.value || !preview.value || !preview.value.can_remove) return false
  if (mode.value === 'delete_data') {
    return preview.value.can_delete_data && confirmedPurge.value
  }
  return true
})

async function load() {
  if (busy.value) return
  loading.value = true
  error.value = ''
  preview.value = undefined
  confirmedPurge.value = false
  try {
    preview.value = await getWebsiteRemovePreview(props.websiteId)
  } catch (reason) {
    error.value = (reason as Error).message
  } finally {
    loading.value = false
  }
}

async function submit() {
  if (!canSubmit.value || !preview.value) return
  busy.value = true
  error.value = ''
  try {
    await removeWebsite(
      props.websiteId,
      mode.value === 'delete_data'
        ? { deleteData: true, confirmation: preview.value.confirmation }
        : { deleteData: false },
    )
    emit('removed')
  } catch (reason) {
    error.value = (reason as Error).message
    confirmedPurge.value = false
    preview.value = undefined
  } finally {
    busy.value = false
  }
}

function close() {
  if (!busy.value) emit('close')
}

onMounted(() => {
  opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
  dialog.value?.showModal()
  load()
})
onBeforeUnmount(() => {
  dialog.value?.close()
  if (opener?.isConnected) opener.focus({ preventScroll: true })
})
</script>
<template>
  <dialog
    ref="dialog"
    class="dialog website-remove-dialog"
    aria-labelledby="website-remove-title"
    @cancel.prevent="close"
  >
    <span class="dialog-icon"><Icon name="trash" :size="23" /></span>
    <h2 id="website-remove-title">移除 {{ preview?.name || name }}？</h2>
    <p v-if="loading" role="status">正在统计该网站关联数据…</p>
    <div v-if="error" class="form-errors" role="alert">
      <p>{{ error }}</p>
      <button type="button" class="button" :disabled="loading" @click="load">重新加载</button>
    </div>

    <template v-if="preview">
      <div v-if="preview.linked_tasks.length" class="form-errors" role="alert">
        <p>该网站仍有 {{ preview.linked_tasks.length }} 个关联监控任务，请先处理后再移除。</p>
      </div>
      <div v-else class="remove-modes" role="radiogroup" aria-label="移除方式">
        <label class="remove-option" :class="{ active: mode === 'keep_data' }">
          <input
            v-model="mode"
            type="radio"
            name="remove-mode"
            value="keep_data"
            :disabled="busy"
          />
          <div>
            <strong>仅移除网站（默认）</strong>
            <p>
              停止采集并结束当前运行周期；保留已有帖子、命中记录、投递历史、运行记录、热榜缓存与去重账本。重新添加后开启新运行周期，不恢复旧活动故障。
            </p>
          </div>
        </label>

        <label class="remove-option danger-option" :class="{ active: mode === 'delete_data' }">
          <input
            v-model="mode"
            type="radio"
            name="remove-mode"
            value="delete_data"
            :disabled="busy"
          />
          <div>
            <strong>移除网站并删除相关业务数据</strong>
            <p>
              永久删除属于该网站的帖子、命中、投递记录、运行历史、连接测试、故障历史、热榜缓存与去重账本，并清理该站点的本地运行状态与调度退避记录。不影响其他网站与共享通知目标（仅服务端明确返回的
              Retry-After 会独立保留至到期）；重新添加后将重新建立采集基线。
            </p>
          </div>
        </label>
      </div>

      <div v-if="preview.can_remove && mode === 'delete_data'" class="remove-impact">
        <p class="remove-impact-head">本次将永久删除的数据明细：</p>
        <ul class="remove-counts" aria-label="待删除数据统计">
          <li v-for="row in countRows" :key="row.label">
            <span>{{ row.label }}</span>
            <strong>{{ row.count }}</strong>
          </li>
        </ul>
        <p v-if="preview.active_leased_deliveries > 0" class="form-errors" role="alert">
          当前有
          {{ preview.active_leased_deliveries }} 条通知或告警正在发送中，请等待几秒后重试完整删除。
        </p>
        <p v-if="preview.site_cooldown_preserved && preview.site_cooldown_until" class="small-note">
          服务端明确返回的 Retry-After 将保留至
          {{
            formatTime(new Date(preview.site_cooldown_until * 1000).toISOString())
          }}，不会因移除重置。
        </p>
        <label v-if="preview.can_delete_data" class="remove-confirm-check">
          <input v-model="confirmedPurge" type="checkbox" :disabled="busy" />
          <span>我已知晓此操作不可撤销，确认永久删除「{{ preview.name }}」的全部相关业务数据</span>
        </label>
      </div>
    </template>

    <div class="dialog-actions">
      <button type="button" class="button" :disabled="busy" @click="close">取消</button>
      <button
        type="button"
        class="button"
        :class="mode === 'delete_data' ? 'danger' : 'primary'"
        :disabled="!canSubmit"
        @click="submit"
      >
        {{ busy ? '正在处理…' : mode === 'delete_data' ? '确认移除并删除数据' : '确认移除' }}
      </button>
    </div>
  </dialog>
</template>
<style scoped>
.website-remove-dialog {
  max-width: 520px;
  max-height: calc(100dvh - 32px);
  overflow-y: auto;
}
.remove-modes {
  display: grid;
  gap: 10px;
  margin: 12px 0;
}
.remove-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: 8px;
  cursor: pointer;
  text-align: left;
}
.remove-option.active {
  border-color: var(--accent);
  background: #fdfbf8;
}
.remove-option.danger-option.active {
  border-color: #c85268;
  background: #fff8f9;
}
.remove-option input {
  margin-top: 3px;
  flex-shrink: 0;
}
.remove-option strong {
  display: block;
  font-size: 14px;
  margin-bottom: 4px;
}
.remove-option p {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--muted);
}
.remove-impact {
  margin: 12px 0;
  padding: 12px;
  border: 1px solid #f0d7dc;
  border-radius: 8px;
  background: #fffafb;
  text-align: left;
}
.remove-impact-head {
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: #8f2d42;
}
.remove-counts {
  list-style: none;
  margin: 0;
  padding: 0;
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 4px 14px;
}
.remove-counts li {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  padding: 3px 0;
  border-bottom: 1px solid #f5e6e9;
}
.remove-counts strong {
  font-variant-numeric: tabular-nums;
}
.remove-confirm-check {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  margin-top: 10px;
  font-size: 12px;
  line-height: 1.5;
  color: #8f2d42;
  cursor: pointer;
}
.remove-confirm-check input {
  margin-top: 2px;
  flex-shrink: 0;
}
.button.danger {
  background: #b8324b;
  border-color: #b8324b;
  color: #fff;
}
@media (max-width: 520px) {
  .remove-counts {
    grid-template-columns: 1fr;
  }
}
</style>
