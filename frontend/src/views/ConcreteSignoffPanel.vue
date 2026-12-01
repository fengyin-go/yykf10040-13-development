<template>
  <div class="signoff-entry">
    <button
      class="btn signoff-trigger"
      type="button"
      data-testid="open-shift-signoff"
      @click="openConsole"
    >
      班次批量签收
      <span v-if="snapshot?.totals?.receipt_count" class="signoff-badge">
        {{ snapshot.totals.receipt_count }} 条回执
      </span>
    </button>

    <div
      v-if="open"
      class="modal-backdrop signoff-backdrop"
      data-testid="signoff-modal"
      @click.self="closeConsole"
    >
      <div class="modal signoff-modal" role="dialog" aria-label="砼浇筑班次批量签收">
        <header class="signoff-head">
          <div>
            <h3>砼浇筑 · 班次批量签收</h3>
            <p>
              勾选本班实际完成的浇筑记录，一次批量签收；每条记录生成一条可查回执，
              签收结果回写作业日志待办，领班凭回执提交本班实际完成量。
            </p>
          </div>
          <button class="btn ghost" type="button" data-testid="signoff-close" @click="closeConsole">
            关闭
          </button>
        </header>

        <p v-if="errorMessage" class="error-text signoff-alert" data-testid="signoff-error">
          {{ errorMessage }}
        </p>
        <p v-else-if="notice" class="signoff-notice" data-testid="signoff-notice">{{ notice }}</p>

        <section class="signoff-section">
          <h4>1. 班次与批次</h4>
          <div class="signoff-form-grid">
            <label class="signoff-field">
              <span>班次</span>
              <input
                v-model="shift"
                list="signoff-shift-options"
                data-testid="signoff-shift"
                placeholder="夜班"
              />
              <datalist id="signoff-shift-options">
                <option value="夜班"></option>
                <option value="白班"></option>
                <option value="早班"></option>
                <option value="下一班"></option>
              </datalist>
            </label>
            <label class="signoff-field">
              <span>班次日期</span>
              <input v-model="shiftDate" type="date" data-testid="signoff-date" />
            </label>
            <label class="signoff-field">
              <span>领班</span>
              <input v-model="foreman" data-testid="signoff-foreman" placeholder="领班姓名" />
            </label>
            <label class="signoff-field signoff-field-grow">
              <span>批次号（响应中断后重送请填原批次号）</span>
              <input
                v-model="batchNo"
                data-testid="signoff-batch-no"
                placeholder="留空自动生成，例如 NIGHT-20261201-01"
              />
            </label>
          </div>
        </section>

        <section class="signoff-section">
          <div class="signoff-section-head">
            <h4>2. 勾选实际完成记录，核对/更正分量</h4>
            <button class="link" type="button" data-testid="signoff-toggle-all" @click="toggleAllEligible">
              {{ allEligibleChecked ? '取消全选' : '全选可签记录' }}
            </button>
          </div>
          <div class="table-scroll signoff-table-scroll">
            <table class="data-table signoff-table">
              <thead>
                <tr>
                  <th class="col-check">选</th>
                  <th>登记编号</th>
                  <th>浇筑部位</th>
                  <th>申报方量</th>
                  <th>已签 / 剩余</th>
                  <th>本班签收方量</th>
                  <th>转出方量</th>
                  <th>转至班次</th>
                  <th>记录状态</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="rec in records"
                  :key="rec.id"
                  :data-testid="`signoff-row-${rec.id}`"
                  :class="{ 'signoff-row-disabled': !canCheck(rec) }"
                >
                  <td class="col-check">
                    <input
                      v-model="selection[rec.id].checked"
                      type="checkbox"
                      :data-testid="`signoff-check-${rec.id}`"
                      :disabled="!canCheck(rec)"
                      @change="onCheckChange(rec)"
                    />
                  </td>
                  <td>{{ rec.code ?? '—' }}</td>
                  <td class="cell-location">{{ rec.location ?? '—' }}</td>
                  <td>{{ fmtQty(rec.declared_quantity) }}</td>
                  <td class="num">
                    {{ fmtQty(rec.signed_quantity) }} / {{ fmtQty(rec.remaining_quantity) }}
                  </td>
                  <td>
                    <input
                      v-model="selection[rec.id].quantity"
                      class="qty-input"
                      type="number"
                      min="0"
                      step="0.1"
                      :data-testid="`signoff-qty-${rec.id}`"
                      :disabled="!selection[rec.id].checked"
                    />
                  </td>
                  <td>
                    <input
                      v-model="selection[rec.id].transferQty"
                      class="qty-input qty-input-sm"
                      type="number"
                      min="0"
                      step="0.1"
                      placeholder="0"
                      :data-testid="`signoff-transfer-qty-${rec.id}`"
                      :disabled="!selection[rec.id].checked"
                    />
                  </td>
                  <td>
                    <input
                      v-model="selection[rec.id].transferShift"
                      class="shift-input"
                      type="text"
                      list="signoff-shift-options"
                      :data-testid="`signoff-transfer-shift-${rec.id}`"
                      :disabled="!selection[rec.id].checked"
                    />
                  </td>
                  <td>
                    <span class="signoff-tag" :class="recordStatusClass(rec.status)">{{ rec.status }}</span>
                    <span v-if="rec.pending_transfers.length" class="signoff-tag tag-warn">
                      待认领 {{ transferPendingText(rec) }}
                    </span>
                  </td>
                </tr>
                <tr v-if="!records.length">
                  <td colspan="9" class="empty-state">暂无砼浇筑记录，请先在本模块登记</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="signoff-summary" data-testid="signoff-selection-summary">
            <span>
              已选 <strong data-testid="signoff-selected-count">{{ selectedCount }}</strong> 条；
              本班合计 <strong data-testid="signoff-selected-total">{{ selectedTotal }}</strong> 方；
              转出 <strong data-testid="signoff-transfer-total">{{ transferTotal }}</strong> 方
            </span>
            <button
              class="btn primary"
              type="button"
              data-testid="signoff-submit"
              :disabled="submitting || selectedCount === 0"
              @click="submitBatch"
            >
              {{ submitting ? '提交中…' : '提交批量签收' }}
            </button>
          </div>
        </section>

        <section v-if="lastResult" class="signoff-section" data-testid="signoff-result">
          <h4>
            3. 批次回执结果
            <span class="signoff-tag" :class="batchStatusClass(lastResult.batch?.status ?? '')">
              {{ lastResult.batch?.status ?? '—' }}
            </span>
            <span v-if="lastResult.replayed" class="signoff-tag tag-replay">原批幂等回放</span>
            <span v-if="lastResult.interrupted" class="signoff-tag tag-interrupt">应答中断</span>
          </h4>
          <p class="signoff-msg" data-testid="signoff-result-message">{{ lastResult.message }}</p>
          <div class="table-scroll">
            <table class="data-table">
              <thead>
                <tr>
                  <th>记录</th><th>申请/签收方量</th><th>转班</th><th>条目状态</th>
                  <th>回执号</th><th>说明 / 实际归入其他班</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="item in lastResult.batch?.items ?? []" :key="item.index">
                  <td>{{ item.record_code ?? item.ref ?? '—' }}</td>
                  <td class="num">{{ item.requested_quantity }} / {{ item.granted_quantity }}</td>
                  <td class="num">
                    <template v-if="item.transfer_quantity">
                      {{ item.transfer_quantity }} → {{ item.transfer_shift }}
                    </template>
                    <template v-else>—</template>
                  </td>
                  <td><span class="signoff-tag" :class="itemStateClass(item.state)">{{ item.state }}</span></td>
                  <td>{{ item.receipt_no ?? '—' }}</td>
                  <td class="cell-reason">
                    {{ item.reason || '已生成逐条签收回执' }}
                    <span v-if="item.other_allocations?.length">
                      ；已归：{{ item.other_allocations
                        .map((a) => `${a.shift} ${a.quantity}方（${a.receipt_no}）`)
                        .join('、') }}
                    </span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <button
            v-if="lastResult.interrupted && lastResult.batch"
            class="btn"
            type="button"
            data-testid="signoff-result-retry"
            :disabled="busyBatch === lastResult.batch.batch_no"
            @click="retryBatch(lastResult.batch.batch_no)"
          >
            {{ busyBatch === lastResult.batch.batch_no ? '重送中…' : '答复中断，重送原批核对' }}
          </button>
        </section>

        <section class="signoff-section">
          <h4>4. 凭回执提交本班实际完成量 → 回写作业日志待办</h4>
          <p class="signoff-hint">
            按上方班次与日期，汇总本班尚未提交的已签回执，生成一条逐条可查的作业日志；
            之后可到「作业日志」对该条目执行「提交日志」。
          </p>
          <div class="signoff-summary">
            <button
              class="btn primary"
              type="button"
              data-testid="signoff-submit-log"
              :disabled="completing"
              @click="submitLog"
            >
              {{ completing ? '回写中…' : '提交本班实际完成量到作业日志' }}
            </button>
            <RouterLink class="link" to="/daily_log" data-testid="signoff-goto-log">
              前往作业日志核对 →
            </RouterLink>
          </div>
          <p v-if="completionResult?.ok" class="signoff-notice" data-testid="signoff-log-result">
            {{ completionResult.message }}（日志编号 {{ completionResult.log_entry?.['登记编号'] ?? '—' }}）
          </p>
        </section>

        <section class="signoff-section">
          <div class="signoff-section-head">
            <h4>5. 批次与逐条回执查询（中断重试 / 欠签 / 转班 / 归班均可查）</h4>
            <button class="link" type="button" data-testid="signoff-refresh" @click="loadSnapshot">
              刷新台账
            </button>
          </div>
          <div class="table-scroll">
            <table class="data-table">
              <thead>
                <tr>
                  <th>批次号</th><th>班次</th><th>日期</th><th>状态</th>
                  <th>已签方量</th><th>重送次数</th><th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="b in snapshot?.batches ?? []"
                  :key="b.batch_no"
                  :data-testid="`signoff-batch-${b.batch_no}`"
                >
                  <td class="cell-batch-no">{{ b.batch_no }}</td>
                  <td>{{ b.shift }}</td>
                  <td>{{ b.shift_date }}</td>
                  <td>
                    <span class="signoff-tag" :class="batchStatusClass(b.status)">{{ b.status }}</span>
                    <span v-if="b.response_state === '响应中断'" class="signoff-tag tag-interrupt">中断</span>
                  </td>
                  <td class="num">{{ b.totals?.signed_quantity ?? 0 }}</td>
                  <td class="num">{{ b.retry_count }}</td>
                  <td class="row-actions">
                    <button
                      class="link"
                      type="button"
                      :data-testid="`signoff-retry-${b.batch_no}`"
                      :disabled="busyBatch === b.batch_no"
                      @click="retryBatch(b.batch_no)"
                    >
                      {{ busyBatch === b.batch_no ? '重送中…' : '重送原批' }}
                    </button>
                    <button class="link" type="button" @click="toggleBatch(b.batch_no)">
                      {{ expandedBatch === b.batch_no ? '收起明细' : '查看明细' }}
                    </button>
                  </td>
                </tr>
                <tr v-if="!(snapshot?.batches?.length)">
                  <td colspan="7" class="empty-state">还没有签收批次</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div v-if="expandedBatch" class="signoff-detail" data-testid="signoff-batch-detail">
            <table class="data-table">
              <thead>
                <tr>
                  <th>记录</th><th>申请</th><th>签收</th><th>转班</th><th>状态</th>
                  <th>回执号</th><th>说明 / 归入其他班</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="it in expandedItems" :key="it.index">
                  <td>{{ it.record_code ?? it.ref ?? '—' }}</td>
                  <td class="num">{{ it.requested_quantity }}</td>
                  <td class="num">{{ it.granted_quantity }}</td>
                  <td class="num">{{ it.transfer_quantity || '—' }}</td>
                  <td><span class="signoff-tag" :class="itemStateClass(it.state)">{{ it.state }}</span></td>
                  <td>{{ it.receipt_no ?? '—' }}</td>
                  <td class="cell-reason">{{ it.reason || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <h5 class="signoff-receipt-title">逐条浇筑签收回执</h5>
          <div class="table-scroll signoff-receipt-scroll">
            <table class="data-table">
              <thead>
                <tr>
                  <th>回执号</th><th>记录</th><th>班次</th><th>方量</th><th>批次号</th>
                  <th>状态</th><th>作业日志回写</th>
                </tr>
              </thead>
              <tbody>
                <tr
                  v-for="r in (snapshot?.receipts ?? []).slice(0, 60)"
                  :key="r.receipt_no"
                  :data-testid="`signoff-receipt-${r.receipt_no}`"
                >
                  <td class="cell-batch-no">{{ r.receipt_no }}</td>
                  <td>{{ r.record_code }}</td>
                  <td>{{ r.shift }}</td>
                  <td class="num">{{ r.volume }}</td>
                  <td class="cell-batch-no">{{ r.batch_no }}</td>
                  <td><span class="signoff-tag tag-ok">{{ r.state }}</span></td>
                  <td>
                    <span v-if="r.completion_no" class="signoff-linked">已回写 {{ r.completion_no }}</span>
                    <span v-else class="signoff-muted">待提交日志</span>
                  </td>
                </tr>
                <tr v-if="!(snapshot?.receipts?.length)">
                  <td colspan="7" class="empty-state">暂无签收回执</td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'

import {
  signoffApi,
  type BatchResult,
  type RecordLedger,
  type SignoffBatch,
  type SignoffSnapshot,
  type SignoffItemInput,
} from '@/api/signoff'

const emit = defineEmits<{ (event: 'changed'): void }>()

interface SelectionState {
  checked: boolean
  quantity: string
  transferQty: string
  transferShift: string
}

function todayLocal(): string {
  const d = new Date()
  const month = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${d.getFullYear()}-${month}-${day}`
}

function fmtQty(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—'
  return Number.isInteger(value) ? String(value) : String(Number(value.toFixed(3)))
}

const open = ref(false)
const loading = ref(false)
const submitting = ref(false)
const completing = ref(false)
const busyBatch = ref<string | null>(null)
const snapshot = ref<SignoffSnapshot | null>(null)
const errorMessage = ref('')
const notice = ref('')
const lastResult = ref<BatchResult | null>(null)
const completionResult = ref<BatchResult | null>(null)
const expandedBatch = ref<string | null>(null)

const shift = ref('夜班')
const shiftDate = ref(todayLocal())
const foreman = ref('')
const batchNo = ref('')
const selection = ref<Record<number, SelectionState>>({})

const records = computed<RecordLedger[]>(() => snapshot.value?.records ?? [])
const selectedRecords = computed<RecordLedger[]>(() =>
  records.value.filter((rec) => selection.value[rec.id]?.checked),
)
const selectedCount = computed(() => selectedRecords.value.length)
const selectedTotal = computed(() =>
  round3(selectedRecords.value.reduce((sum, rec) => sum + parseNum(selection.value[rec.id]?.quantity), 0)),
)
const transferTotal = computed(() =>
  round3(selectedRecords.value.reduce((sum, rec) => sum + parseNum(selection.value[rec.id]?.transferQty), 0)),
)
const allEligibleChecked = computed(() => {
  const eligible = records.value.filter((rec) => canCheck(rec))
  return eligible.length > 0 && eligible.every((rec) => selection.value[rec.id]?.checked)
})
const expandedItems = computed(() => {
  const batch: SignoffBatch | undefined = snapshot.value?.batches.find(
    (b) => b.batch_no === expandedBatch.value,
  )
  return batch?.items ?? []
})

function parseNum(value: string | undefined): number {
  if (value === undefined || value.trim() === '') return 0
  const n = Number(value)
  return Number.isFinite(n) ? n : 0
}

function round3(n: number): number {
  return Math.round(n * 1000) / 1000
}

function canCheck(rec: RecordLedger): boolean {
  if (!rec.eligible || rec.withdrawn) return false
  // 已签满（剩余为 0）的记录不能再进新批次；原批重放走「重送原批」。
  return rec.remaining_quantity === null || rec.remaining_quantity > 0
}

function isFull(rec: RecordLedger): boolean {
  return rec.remaining_quantity !== null && rec.remaining_quantity <= 0 && rec.receipt_count > 0
}

function defaultQuantity(rec: RecordLedger): string {
  if (rec.remaining_quantity !== null && rec.remaining_quantity > 0) return String(rec.remaining_quantity)
  if (rec.declared_quantity !== null) return String(rec.declared_quantity)
  return ''
}

function ensureSelection(rows: RecordLedger[]) {
  const next: Record<number, SelectionState> = { ...selection.value }
  for (const rec of rows) {
    if (!next[rec.id]) {
      next[rec.id] = {
        checked: false,
        quantity: defaultQuantity(rec),
        transferQty: '',
        transferShift: '下一班',
      }
    }
  }
  selection.value = next
}

async function loadSnapshot() {
  loading.value = true
  errorMessage.value = ''
  try {
    const result = await signoffApi.snapshot()
    if (result.status === 200 && result.data?.ok) {
      snapshot.value = result.data
      ensureSelection(result.data.records)
    } else {
      errorMessage.value = '签收台账读取失败，请确认后端服务已启动'
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '签收台账读取失败'
  } finally {
    loading.value = false
  }
}

function openConsole() {
  open.value = true
  notice.value = ''
  void loadSnapshot()
}

function closeConsole() {
  open.value = false
}

function onCheckChange(rec: RecordLedger) {
  const state = selection.value[rec.id]
  if (state?.checked && (!state.quantity || parseNum(state.quantity) <= 0)) {
    state.quantity = defaultQuantity(rec)
  }
}

function toggleAllEligible() {
  const target = !allEligibleChecked.value
  const next = { ...selection.value }
  for (const rec of records.value) {
    if (!canCheck(rec)) continue
    const current = next[rec.id] ?? {
      checked: false,
      quantity: defaultQuantity(rec),
      transferQty: '',
      transferShift: '下一班',
    }
    current.checked = target
    if (target && (!current.quantity || parseNum(current.quantity) <= 0)) {
      current.quantity = defaultQuantity(rec)
    }
    next[rec.id] = current
  }
  selection.value = next
}

function buildItems(): SignoffItemInput[] {
  const items: SignoffItemInput[] = []
  for (const rec of selectedRecords.value) {
    const state = selection.value[rec.id]
    const quantity = parseNum(state?.quantity)
    if (quantity <= 0) {
      throw new Error(`请填写 ${rec.code ?? rec.id} 的本班签收方量（大于 0）`)
    }
    const item: SignoffItemInput = { id: rec.id, code: rec.code ?? undefined, quantity }
    const transferQty = parseNum(state?.transferQty)
    if (transferQty > 0) {
      item.transfer_quantity = transferQty
      item.transfer_shift = state?.transferShift.trim() || undefined
    }
    items.push(item)
  }
  return items
}

async function submitBatch() {
  if (submitting.value) return
  errorMessage.value = ''
  notice.value = ''
  lastResult.value = null
  let items: SignoffItemInput[]
  try {
    items = buildItems()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '批次条目校验失败'
    return
  }
  if (!shift.value.trim()) {
    errorMessage.value = '请填写班次（如 夜班）'
    return
  }
  submitting.value = true
  try {
    const result = await signoffApi.submitBatch({
      batch_no: batchNo.value.trim() || undefined,
      shift: shift.value.trim(),
      shift_date: shiftDate.value || undefined,
      foreman: foreman.value.trim() || undefined,
      items,
    })
    lastResult.value = result.data
    if (result.status === 504 && result.data?.interrupted) {
      notice.value = '批次已提交但应答中断；服务端通常已登记，请用同一批次号点「重送原批」核对，不会重复计数。'
    } else if (result.data?.ok) {
      notice.value = result.data.message
      batchNo.value = ''
      emit('changed')
    } else {
      errorMessage.value = result.data?.message || '批次签收未成功，请按条目说明核对'
    }
    await loadSnapshot()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '批次提交失败'
  } finally {
    submitting.value = false
  }
}

async function retryBatch(batchNo: string) {
  if (busyBatch.value) return
  busyBatch.value = batchNo
  errorMessage.value = ''
  notice.value = ''
  try {
    const result = await signoffApi.retryBatch(batchNo)
    lastResult.value = result.data
    if (result.data?.ok) {
      notice.value = result.data.message
      emit('changed')
    } else {
      errorMessage.value = result.data?.message || '原批重送失败'
    }
    await loadSnapshot()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '原批重送失败'
  } finally {
    busyBatch.value = null
  }
}

async function submitLog() {
  if (completing.value) return
  completing.value = true
  completionResult.value = null
  errorMessage.value = ''
  try {
    const result = await signoffApi.submitCompletion({
      shift: shift.value.trim(),
      shift_date: shiftDate.value || undefined,
      foreman: foreman.value.trim() || undefined,
    })
    completionResult.value = result.data
    if (result.data?.ok) {
      notice.value = result.data.message
      emit('changed')
      await loadSnapshot()
    } else {
      errorMessage.value = result.data?.message || '作业日志回写失败'
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '作业日志回写失败'
  } finally {
    completing.value = false
  }
}

function toggleBatch(batchNo: string) {
  expandedBatch.value = expandedBatch.value === batchNo ? null : batchNo
}

function transferPendingText(rec: RecordLedger): string {
  return rec.pending_transfers.map((t) => `${t.to_shift} ${fmtQty(t.quantity)}方`).join('、')
}

function batchStatusClass(status: string): string {
  if (status === '已签收') return 'tag-ok'
  if (status === '部分签收') return 'tag-warn'
  if (status === '签收失败') return 'tag-bad'
  return 'tag-muted'
}

function itemStateClass(state: string): string {
  if (state === '已签收') return 'tag-ok'
  if (state === '欠签') return 'tag-warn'
  if (state === '已撤回') return 'tag-muted'
  return 'tag-bad'
}

function recordStatusClass(status: string): string {
  if (status === '已确认') return 'tag-ok'
  if (status === '待确认') return 'tag-warn'
  if (status === '已撤回') return 'tag-bad'
  return 'tag-muted'
}

// 组件挂载后不主动拉取（弹窗打开时才拉），避免在每个模块页产生多余请求。
void loading
</script>

<style scoped>
.signoff-entry {
  display: inline-flex;
  align-items: center;
}
.signoff-trigger {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  background: #175849;
  border-color: #175849;
  color: #fff;
  font-weight: 600;
}
.signoff-trigger:hover {
  background: #124438;
}
.signoff-badge {
  background: rgba(255, 255, 255, 0.22);
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 12px;
  font-weight: 400;
}
.signoff-backdrop {
  z-index: 40;
  align-items: start;
  padding: 24px 16px;
}
.signoff-modal {
  width: min(1120px, 97vw);
  max-height: 92vh;
  padding: 22px 24px;
}
.signoff-head {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  align-items: flex-start;
  border-bottom: 1px solid var(--border);
  padding-bottom: 12px;
  margin-bottom: 12px;
}
.signoff-head h3 {
  margin: 0 0 6px;
  font-size: 20px;
}
.signoff-head p {
  margin: 0;
  color: var(--muted);
  font-size: 13px;
  line-height: 1.6;
  max-width: 760px;
}
.signoff-section {
  border: 1px solid var(--border);
  border-radius: 10px;
  background: #fbfdfc;
  padding: 14px 16px;
  margin-bottom: 14px;
}
.signoff-section h4 {
  margin: 0 0 10px;
  font-size: 15px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.signoff-section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
.signoff-section-head h4 {
  margin: 0;
}
.signoff-form-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(140px, 1fr));
  gap: 12px;
}
.signoff-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.signoff-field input {
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px;
  min-height: 38px;
}
.signoff-field-grow {
  grid-column: span 1;
}
.signoff-table-scroll {
  max-height: 320px;
  overflow: auto;
  border-radius: 8px;
}
.signoff-table {
  min-width: 900px;
}
.col-check {
  width: 40px;
  text-align: center;
}
.col-check input {
  width: 16px;
  height: 16px;
  cursor: pointer;
}
.cell-location {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.cell-batch-no {
  font-family: 'IBM Plex Mono', monospace;
  font-size: 12px;
  white-space: nowrap;
}
.cell-reason {
  min-width: 220px;
  color: #475569;
  font-size: 12px;
  line-height: 1.5;
}
.num {
  text-align: right;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.qty-input,
.shift-input {
  width: 96px;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 6px 8px;
  font: inherit;
  font-size: 13px;
}
.qty-input-sm {
  width: 76px;
}
.shift-input {
  width: 104px;
}
.qty-input:disabled,
.shift-input:disabled {
  background: #f1f5f3;
  color: #94a3b8;
}
.signoff-row-disabled {
  opacity: 0.62;
}
.signoff-summary {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-top: 12px;
  padding: 10px 12px;
  background: #eef4ef;
  border-radius: 8px;
  font-size: 13px;
}
.signoff-summary strong {
  font-size: 16px;
  color: #175849;
}
.signoff-alert {
  margin: 0 0 10px;
  padding: 8px 12px;
  background: #fef3f2;
  border: 1px solid #fecdca;
  border-radius: 8px;
}
.signoff-notice {
  margin: 0 0 10px;
  padding: 8px 12px;
  background: #ecfdf3;
  border: 1px solid #abefc6;
  color: #067647;
  border-radius: 8px;
  font-size: 13px;
  line-height: 1.6;
}
.signoff-msg {
  margin: 4px 0 10px;
  font-size: 13px;
  color: #334155;
}
.signoff-hint {
  margin: 0 0 10px;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.6;
}
.signoff-tag {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 10px;
  font-size: 12px;
  line-height: 1.7;
  white-space: nowrap;
  background: #e2e8f0;
  color: #334155;
}
.tag-ok {
  background: #d1fadf;
  color: #067647;
}
.tag-warn {
  background: #fef0c7;
  color: #b54708;
}
.tag-bad {
  background: #fee4e2;
  color: #b42318;
}
.tag-muted {
  background: #e4e7ec;
  color: #475467;
}
.tag-replay {
  background: #e0eaff;
  color: #1849a9;
}
.tag-interrupt {
  background: #fffaeb;
  color: #b54708;
  border: 1px dashed #f79009;
}
.signoff-detail {
  margin-top: 12px;
  border: 1px dashed var(--border);
  border-radius: 8px;
  padding: 8px;
  overflow-x: auto;
}
.signoff-receipt-title {
  margin: 14px 0 8px;
  font-size: 14px;
}
.signoff-receipt-scroll {
  max-height: 260px;
}
.signoff-linked {
  color: #067647;
  font-size: 12px;
}
.signoff-muted {
  color: var(--muted);
  font-size: 12px;
}
@media (max-width: 900px) {
  .signoff-form-grid {
    grid-template-columns: repeat(2, minmax(140px, 1fr));
  }
}
</style>
