<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <template v-for="row in rows" :key="String(row.id)">
        <tr :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>
            <div>{{ row.status }}</div>
            <small v-if="row.投递阶段 && row.投递阶段 !== row.status" class="muted">{{ row.投递阶段 }}</small>
          </td>
          <td class="row-actions">
            <button
              v-if="meta.key === 'report_gen'"
              class="link detail-link"
              type="button"
              :data-testid="`open-report-${row.id}`"
              @click="openDetail(row)"
            >
              版次/回执
            </button>
            <button
              v-if="meta.key === 'report_dist'"
              class="link detail-link"
              type="button"
              :data-testid="`open-delivery-${row.id}`"
              @click="openDetail(row)"
            >
              打开投递
            </button>
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="isReportGen" class="inline-version-row" :data-testid="`inline-report-summary-${row.id}`">
          <td :colspan="meta.fields.length + 2">
            <div class="inline-report-grid">
              <span class="inline-title">版次：</span>
              <span
                v-for="version in row.版次列表 || []"
                :key="`inline-${row.id}-${version.版次号}`"
                class="inline-version-pill"
                :data-inline-version="String(version.报告版次 || '')"
              >
                第{{ version.版次号 }}版 {{ version.报告版次 }}：
                <strong :class="version.可分发 ? 'ok-text' : 'muted'">
                  {{ version.可分发 ? '可分发' : '不可分发' }}
                </strong>
                ；{{ version.已送达 ? `已送达 ${(version.已送达接收方 || []).join('、')}` : '暂无签收' }}
              </span>
              <span v-if="!(row.版次列表 || []).length" class="muted">尚无已持久化版次</span>
              <span class="inline-progress">
                补跑进度：{{ row.补跑当前步骤 || row.补跑状态 || '—' }}
              </span>
            </div>
          </td>
        </tr>
        </template>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <div
      v-if="detailRow"
      class="modal-backdrop"
      data-testid="detail-modal"
      @click.self="closeDetail"
    >
      <section class="modal detail-modal" :data-testid="`${meta.key}-detail`">
        <header class="detail-head">
          <div>
            <h3 v-if="isReportGen" data-testid="report-detail-title">
              报告 {{ detailRow.报告编码 }} / 版次与签收核对 #{{ detailRow.id }}
            </h3>
            <h3 v-else data-testid="delivery-detail-title">某次投递 #{{ detailRow.id }}</h3>
            <p class="muted">
              {{ detailRow.报告编码 }}
              <template v-if="detailRow.接收方"> · {{ detailRow.接收方 }} · {{ detailRow.分发渠道 }}</template>
            </p>
          </div>
          <button class="btn" type="button" data-testid="close-detail" @click="closeDetail">关闭</button>
        </header>

        <!-- 报告生成器：各版可分发、哪一版送达、补跑实际步骤 -->
        <div v-if="isReportGen" data-testid="report-detail" data-workspace="report-workspace">
          <div class="detail-actions" data-testid="report-actions">
            <button
              v-for="action in reportDetailActions"
              :key="action"
              class="btn"
              type="button"
              :data-testid="`detail-action-${action}`"
              @click="runAction(action, detailRow, batchContext())"
            >
              {{ action }}
            </button>
            <input
              v-model="batchInput"
              class="context-input"
              data-testid="confirmation-batch-selector"
              placeholder="可选：指定同批确认批次"
            />
          </div>

          <div class="detail-actions">
            <button class="btn" type="button" data-testid="detail-reconcile" @click="runAction('核对版本及签收', detailRow)">
              刷新并核对版本/签收
            </button>
            <input
              v-model="newReceiver"
              class="context-input"
              data-testid="new-delivery-receiver"
              placeholder="新派送接收方，如：丁"
            />
            <button
              class="btn primary"
              type="button"
              data-testid="detail-new-delivery"
              @click="submitNewDelivery"
            >
              发起一笔新派送
            </button>
          </div>

          <p class="muted" data-testid="persisted-version-check">
            已同步核对持久保存的版本及签收：{{ detailRow.持久化核对?.持久化版次数 || 0 }} 个版次、
            {{ detailRow.持久化核对?.签收凭证数 || 0 }} 份凭证；刷新后可凭报告版次回执追回实际分发记录。
          </p>

          <section class="detail-section" data-testid="rerun-progress">
            <h4>补跑实际到了哪步</h4>
            <p><strong>当前步骤：</strong>{{ detailRow.补跑当前步骤 || '—' }}</p>
            <p><strong>补跑状态：</strong>{{ detailRow.补跑状态 || detailRow.status }}</p>
            <ol v-if="lastRun" class="step-list">
              <li v-for="step in lastRun.步骤列表 || []" :key="step.步骤" :data-step-status="step.状态">
                <span>{{ step.步骤 }}</span>
                <em>{{ step.状态 }}</em>
                <small v-if="step.说明">{{ step.说明 }}</small>
              </li>
            </ol>
            <p v-else class="muted">暂无补跑步骤；执行补跑生成后会持久化每一步。</p>
          </section>

          <section class="detail-section" data-testid="report-versions">
            <h4>各版是否可分发、哪一份已送达</h4>
            <article
              v-for="version in detailRow.版次列表 || []"
              :key="String(version.版次号)"
              class="version-card"
              :class="{ focused: isFocusVersion(version) }"
              :data-testid="`report-version-${version.版次号}`"
              :data-version="String(version.报告版次 || '')"
            >
              <header class="card-head">
                <strong>第 {{ version.版次号 }} 版 · {{ version.报告版次 }}</strong>
                <span :data-testid="`version-distributable-${version.版次号}`">
                  {{ version.可分发 ? '可分发' : '不可分发' }}
                </span>
                <span :data-testid="`version-delivered-${version.版次号}`">
                  {{ version.已送达 ? `已送达：${(version.已送达接收方 || []).join('、')}` : '暂无签收' }}
                </span>
              </header>
              <p><strong>分发判断：</strong>{{ version.分发状态 || '—' }}</p>
              <p><strong>内容：</strong>{{ version.内容?.摘要 || version.内容快照 || '—' }}</p>
              <p><strong>采用依据：</strong>{{ version.采用依据 || '—' }}</p>
            </article>
          </section>

          <section class="detail-section" data-testid="report-related-deliveries">
            <h4>凭报告版次回执追回实际分发记录</h4>
            <button class="btn ghost" type="button" data-testid="load-related-deliveries" @click="loadRelatedDeliveries">
              刷新本报告分发记录
            </button>
            <p v-if="detailRow.最近回执追回" class="muted" data-testid="receipt-trace-result">
              最近按回执/版次追回 {{ detailRow.最近回执追回.追回数量 }} 笔实际分发记录
            </p>
            <ul class="related-list">
              <li v-for="delivery in relatedDeliveries" :key="delivery.id">
                <span>
                  {{ delivery.分发批次 }} → {{ delivery.接收方 }}；
                  实际版次：{{ delivery.实际报告版次 || '未领取' }}；
                  状态：{{ delivery.status }}
                </span>
                <button
                  class="link"
                  type="button"
                  :data-testid="`goto-delivery-${delivery.id}`"
                  @click="goToDelivery(Number(delivery.id))"
                >
                  打开投递
                </button>
              </li>
              <li v-if="!relatedDeliveries.length" class="muted">暂无分发记录。</li>
            </ul>
          </section>
        </div>

        <!-- 报告分发：回到所用报告，待接力发送与签收凭证分离 -->
        <div v-else data-testid="delivery-detail" data-workspace="delivery-workspace">
          <section class="detail-section used-report" data-testid="used-report" :data-version="String(detailRow.实际报告版次 || '')">
            <h4>这次投递使用的报告</h4>
            <p v-if="detailRow.实际报告版次">
              报告 <strong>{{ detailRow.报告编码 }}</strong>，实际领取版次
              <strong data-testid="claimed-version-label">{{ detailRow.实际报告版次 }}</strong>
              <small class="muted">指纹 {{ detailRow.版次指纹 || '—' }}</small>
            </p>
            <p v-else data-testid="registration-only">
              这笔请求只完成登记，还没有领用报告内容；领取时才会固定实际版次。
            </p>
            <button class="btn primary" type="button" data-testid="back-to-report" @click="backToReport">
              回到该次使用的报告
            </button>
          </section>

          <div class="detail-actions" data-testid="delivery-actions">
            <button
              v-for="action in distDetailActions"
              :key="action"
              class="btn"
              type="button"
              :data-testid="`detail-action-${action}`"
              @click="runAction(action, detailRow, receiptContext())"
            >
              {{ action }}
            </button>
            <input
              v-model="receiptInput"
              class="context-input"
              data-testid="receipt-selector"
              placeholder="可选：指定回执编号/渠道回执号"
            />
          </div>

          <section class="detail-section" data-testid="claimed-content-basis">
            <h4>实际领取的版次、内容及采用依据</h4>
            <p><strong>实际版次：</strong>{{ detailRow.实际报告版次 || '尚未领取' }}</p>
            <p><strong>内容：</strong>{{ detailRow.实际报告内容?.摘要 || detailRow.内容快照 || '领取后保存内容快照' }}</p>
            <p><strong>采用依据：</strong>{{ detailRow.采用依据 || '尚未领取，因此没有采用依据' }}</p>
          </section>

          <section class="detail-section" data-testid="pending-sends">
            <h4>待接力的发送</h4>
            <article v-for="(item, index) in detailRow.待接力发送 || []" :key="`pending-${index}`" class="pending-card">
              <header class="card-head">
                <strong>{{ item.类型 }}</strong>
                <span>{{ item.状态 }}</span>
              </header>
              <p>版次：{{ item.实际报告版次 || '未领取' }}；接收方：{{ item.接收方 || detailRow.接收方 }}</p>
              <p v-if="item.发送编号">发送记录：{{ item.发送编号 }}</p>
              <p v-if="item.回执编号">回执：{{ item.回执编号 }}</p>
            </article>
            <p v-if="!(detailRow.待接力发送 || []).length" class="muted">没有待接力发送。</p>
          </section>

          <section class="detail-section" data-testid="signed-receipts">
            <h4>已签收凭证</h4>
            <article v-for="voucher in detailRow.签收凭证 || []" :key="String(voucher.回执编号)" class="voucher-card">
              <header class="card-head">
                <strong>{{ voucher.回执编号 }}</strong>
                <span>已签收</span>
              </header>
              <p>实际版次：<strong>{{ voucher.报告版次 }}</strong>（指纹 {{ voucher.版次指纹 || '—' }}）</p>
              <p>接收方：{{ voucher.接收方 }}；渠道：{{ voucher.分发渠道 }}；签收时间：{{ voucher.签收时间 }}</p>
            </article>
            <p v-if="!(detailRow.签收凭证 || []).length" class="muted">
              暂无已签收凭证。找不到确认回执时，记录会保持登记/中断/在途，不会直接变成失败或已送达。
            </p>
          </section>

          <section class="detail-section" data-testid="conclusion-trace">
            <h4>送达明细回查：对应报告的检验和归因结果</h4>
            <h5>检验结果</h5>
            <pre class="json-box" data-testid="trace-tests">{{ formatJson(detailRow.结论回查?.检验结果 || detailRow.检验结果 || []) }}</pre>
            <h5>归因结果</h5>
            <pre class="json-box" data-testid="trace-attrs">{{ formatJson(detailRow.结论回查?.归因结果 || detailRow.归因结果 || []) }}</pre>
          </section>
        </div>
      </section>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="successMessage" class="success-text" data-testid="action-success">{{ successMessage }}</span>
      <span v-if="errorMessage" class="error-text" data-testid="action-error">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

import {
  createEntry,
  downloadEntries,
  getEntry,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string; entryId?: string }>()
const route = useRoute()
const router = useRouter()
const meta = moduleMeta(props.moduleKey)
const isReportGen = computed(() => meta.key === 'report_gen')
const rows = ref<any[]>([])
const total = ref(0)
const errorMessage = ref('')
const successMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})

const detailId = ref<number | null>(null)
const detailRow = ref<any>(null)
const relatedDeliveries = ref<any[]>([])
const newReceiver = ref('')
const receiptInput = ref('')
const batchInput = ref('')
const focusVersion = ref('')
const distDetailActions = ['领取报告', '开始分发', '继续发送', '补收回执', '重试分发', '模拟中断']
const reportDetailActions = ['开始生成', '重试生成', '补跑生成', '核对版本及签收']

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)
const lastRun = computed<any | null>(() => {
  const records = detailRow.value?.补跑记录
  return Array.isArray(records) && records.length ? records[records.length - 1] : null
})

function formatJson(value: unknown): string {
  return JSON.stringify(value, null, 2)
}

function receiptContext(): Record<string, unknown> {
  return receiptInput.value.trim() ? { 回执编号: receiptInput.value.trim() } : {}
}

function batchContext(): Record<string, unknown> {
  return batchInput.value.trim() ? { 结论确认批次: batchInput.value.trim() } : {}
}

function isFocusVersion(version: any): boolean {
  const target = focusVersion.value
  if (!target) return false
  return String(version.报告版次) === target || String(version.版次) === target || String(version.版次号) === target
}

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function refreshDetail() {
  if (detailId.value == null) return
  try {
    detailRow.value = await getEntry(meta.key, detailId.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '详情读取失败'
  }
}

async function loadRelatedDeliveries() {
  if (!detailRow.value?.报告编码) return
  try {
    const payload = await listEntries('report_dist', {
      报告编码: String(detailRow.value.报告编码),
      size: '200',
    })
    relatedDeliveries.value = payload.items
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '分发记录读取失败'
  }
}

async function openDetail(row: EntryRow | { id: number }) {
  const targetId = Number(row.id)
  detailId.value = targetId
  detailRow.value = '报告编码' in row ? row : null
  relatedDeliveries.value = []
  await refreshDetail()
  if (isReportGen.value) await loadRelatedDeliveries()

  // 把打开的投递/报告写入 URL，浏览器刷新后仍能回到同一明细。
  const queryKey = meta.key === 'report_dist' ? 'deliveryId' : 'reportId'
  if (route.query[queryKey] !== String(targetId) && props.moduleKey.startsWith('report_')) {
    await router.replace({ path: `/${meta.key}`, query: { [queryKey]: String(targetId) } })
  }
}

function closeDetail() {
  detailId.value = null
  detailRow.value = null
  relatedDeliveries.value = []
  focusVersion.value = ''
  if (route.query.deliveryId || route.query.reportId || route.query.reportCode || props.entryId) {
    void router.replace({ path: `/${meta.key}` })
  }
}

async function runAction(action: string, row: EntryRow | any, context: Record<string, unknown> = {}) {
  errorMessage.value = ''
  successMessage.value = ''
  const actionContext = { ...context }
  if (action === '重试生成' && meta.key === 'report_gen' && !('auto_start' in actionContext)) {
    actionContext.auto_start = true
  }
  try {
    const result = await applyAction(meta.key, Number(row.id), action, actionContext)
    if (!result.ok) errorMessage.value = result.message
    else successMessage.value = result.message
    await reload()
    if (detailId.value === Number(row.id)) await refreshDetail()
    if (isReportGen.value && detailId.value === Number(row.id)) await loadRelatedDeliveries()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
    await reload()
    if (detailId.value === Number(row.id)) await refreshDetail()
  }
}

async function submitNewDelivery() {
  const receiver = newReceiver.value.trim()
  if (!receiver) {
    errorMessage.value = '请填写新派送的接收方'
    return
  }
  await runAction('发起新派送', detailRow.value, { 接收方: receiver })
  newReceiver.value = ''
}

function backToReport() {
  const delivery = detailRow.value
  if (!delivery?.报告编码) return
  const query: Record<string, string> = {
    reportCode: String(delivery.报告编码),
    version: String(delivery.实际报告版次 || ''),
  }
  if (delivery.报告ID) query.reportId = String(delivery.报告ID)
  void router.push({ path: '/report_gen', query })
}

function goToDelivery(id: number) {
  void router.push({ path: '/report_dist', query: { deliveryId: String(id) } })
}

async function applyRouteQuery() {
  const query = route.query
  const paramId = props.entryId || (route.params.entryId ? String(route.params.entryId) : '')
  if (meta.key === 'report_dist') {
    const deliveryId = query.deliveryId || paramId
    if (deliveryId && detailId.value !== Number(deliveryId)) {
      await openDetail({ id: Number(deliveryId) })
    }
  }
  if (meta.key === 'report_gen') {
    const reportId = query.reportId || (/^\d+$/.test(paramId) ? paramId : '')
    if (query.version) focusVersion.value = String(query.version)
    if (reportId && detailId.value !== Number(reportId)) {
      await openDetail({ id: Number(reportId) })
    } else if (query.reportCode && !detailId.value) {
      const payload = await listEntries('report_gen', { size: '200' })
      const target = payload.items.find((item) => String(item.报告编码) === String(query.reportCode))
      if (target) await openDetail(target)
    }
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

watch(
  () => [
    props.moduleKey,
    props.entryId,
    route.query.deliveryId,
    route.query.reportId,
    route.query.reportCode,
  ],
  async (next, previous) => {
    if (!previous || next[0] !== previous[0]) {
      detailId.value = null
      detailRow.value = null
      filters.value = {}
      await reload()
    }
    await applyRouteQuery()
  },
)

onMounted(async () => {
  await reload()
  await applyRouteQuery()
})
</script>
