/** 砼浇筑·班次批量签收接口封装：批次幂等提交、原批重送、回执查询与日志回写。 */
import { request } from './client'

export interface SignoffAllocation {
  shift: string
  shift_code?: string
  quantity: number
  receipt_no?: string
  batch_no?: string
  foreman?: string | null
  created_at?: string
}

export interface RecordLedger {
  id: number
  code?: string
  location?: string
  mix_code?: string
  status: string
  withdrawn: boolean
  eligible: boolean
  declared_quantity: number | null
  signed_quantity: number
  remaining_quantity: number | null
  receipt_count: number
  allocations: SignoffAllocation[]
  pending_transfers: { transfer_no: string; to_shift: string; quantity: number; batch_no: string }[]
}

export interface SignoffReceipt {
  receipt_no: string
  batch_no: string
  shift: string
  shift_code: string
  shift_date: string
  foreman?: string | null
  concrete_id: number
  record_code: string
  location?: string
  mix_code?: string
  volume: number
  original_volume?: number
  kind?: string
  state: string
  transfer_no?: string | null
  completion_no?: string | null
  log_id?: number | null
  adjustments?: unknown[]
  created_at: string
}

export interface SignoffItemResult {
  index: number
  ref?: string | number | null
  concrete_id?: number | null
  record_code?: string | null
  location?: string | null
  requested_quantity: number
  checked_quantity?: number | null
  transfer_quantity: number
  transfer_shift?: string | null
  granted_quantity: number
  state: string
  receipt_no?: string | null
  transfer_no?: string | null
  reason?: string | null
  other_allocations: SignoffAllocation[]
  declared_quantity?: number | null
  allocated_before?: number
  remaining_quantity?: number | null
}

export interface SignoffBatch {
  batch_no: string
  shift: string
  shift_code: string
  shift_date: string
  foreman?: string | null
  note?: string | null
  status: string
  response_state: string
  items: SignoffItemResult[]
  totals: Record<string, number>
  retry_count: number
  created_at: string
  updated_at: string
  last_retried_at?: string
}

export interface SignoffTransfer {
  transfer_no: string
  batch_no: string
  record_code?: string
  concrete_id: number
  location?: string
  from_shift: string
  to_shift: string
  quantity: number
  state: string
  claim_batch_no?: string | null
  claim_receipt_no?: string | null
  created_at: string
}

export interface SignoffCompletion {
  completion_no: string
  shift: string
  shift_code: string
  shift_date: string
  foreman: string
  note?: string
  receipt_nos: string[]
  batch_nos: string[]
  volume: number
  receipt_count: number
  log_id: number
  log_code: string
  confirmed: boolean
  created_at: string
}

export interface ShiftSummary {
  shift: string
  shift_code?: string
  receipt_count: number
  volume: number
  records: string[]
  batch_nos: string[]
  foremen: string[]
}

export interface SignoffSnapshot {
  ok: boolean
  records: RecordLedger[]
  shifts: ShiftSummary[]
  batches: SignoffBatch[]
  receipts: SignoffReceipt[]
  transfers: SignoffTransfer[]
  completions: SignoffCompletion[]
  daily_log_todos: Array<Record<string, unknown>>
  totals: Record<string, number>
  summary_cn?: Record<string, number>
}

export interface BatchResult {
  ok: boolean
  message: string
  replayed?: boolean
  interrupted?: boolean
  batch: SignoffBatch | null
  summary?: Record<string, number>
  completion?: SignoffCompletion | null
  log_entry?: Record<string, unknown> | null
}

export interface SignoffItemInput {
  id?: number
  code?: string
  quantity: number
  checked_quantity?: number
  transfer_quantity?: number
  transfer_shift?: string
}

export interface BatchSubmitInput {
  batch_no?: string
  shift: string
  shift_date?: string
  foreman?: string
  note?: string
  items: SignoffItemInput[]
  fault?: string
}

interface CallResult<T> {
  status: number
  data: T
}

async function call<T>(path: string, init?: RequestInit): Promise<CallResult<T>> {
  const response = await request(path, init)
  let data: unknown = null
  try {
    data = await response.json()
  } catch {
    data = null
  }
  return { status: response.status, data: data as T }
}

function postJson<T>(path: string, body: unknown): Promise<CallResult<T>> {
  return call<T>(path, { method: 'POST', body: JSON.stringify(body) })
}

export const signoffApi = {
  snapshot: () => call<SignoffSnapshot>('/api/concrete/signoff'),
  submitBatch: (body: BatchSubmitInput) =>
    postJson<BatchResult>('/api/concrete/signoff/batches', body),
  retryBatch: (batchNo: string) =>
    postJson<BatchResult>(`/api/concrete/signoff/batches/${encodeURIComponent(batchNo)}/retry`, {}),
  correctItem: (batchNo: string, body: Record<string, unknown>) =>
    postJson<BatchResult>(`/api/concrete/signoff/batches/${encodeURIComponent(batchNo)}/correct`, body),
  submitCompletion: (body: {
    shift: string
    shift_date?: string
    foreman?: string
    record_codes?: string[]
    receipt_nos?: string[]
    batch_nos?: string[]
  }) => postJson<BatchResult>('/api/concrete/signoff/shift-completions', body),
}
