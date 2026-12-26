/** 自动化结果附带的结构化上下文 */
export interface AutomationResultExtra {
  needs_manual?: boolean
  current_url?: string
  reason_code?: string
  [key: string]: unknown
}

/** 自动化 WebSocket 的消息结构 */
export type AutomationJobStatus = 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'

export interface StepMsg {
  type: 'step' | 'result' | 'error' | 'snapshot' | 'noop'
  step?: number
  name?: string
  status?: string
  message?: string
  success?: boolean
  duration_ms?: number
  timestamp?: string
  error_code?: string
  extra?: AutomationResultExtra
  job_id?: string
  account_id?: number
  account_email?: string
  action?: string
  op_key?: string
  slot_type?: 'browser' | 'http' | string
  cancelling?: boolean
  steps?: StepMsg[]
  result?: StepMsg | null
  started_at?: number
  finished_at?: number | null
}

/** 服务端托管的自动化任务快照 */
export interface AutomationJobSnapshot {
  job_id: string
  account_id: number
  account_email?: string
  action: string
  op_key: string
  slot_type?: 'browser' | 'http' | string
  status: AutomationJobStatus
  cancelling?: boolean
  steps: StepMsg[]
  result: StepMsg | null
  started_at: number
  finished_at: number | null
}

/** 单个账号当前自动化操作的运行时状态（跨页面共享） */
export interface AccountOpState {
  runningOpKey: string | null
  lastOpKey: string | null
  queued?: boolean
  cancelling?: boolean
  steps: StepMsg[]
  resultMsg: string
  resultSuccess: boolean | null
  resultErrorCode: string | null
  resultExtra: AutomationResultExtra | null
}

export function isAutomationJobActive(
  status: AutomationJobStatus | string | null | undefined,
): boolean {
  return status === 'queued' || status === 'running'
}

export function isAccountOpQueued(opState: AccountOpState | null | undefined): boolean {
  return Boolean(opState?.runningOpKey && opState?.queued)
}

export function isAccountOpCancelling(opState: AccountOpState | null | undefined): boolean {
  return Boolean(opState?.runningOpKey && opState?.cancelling)
}

export function isAccountOpCancelled(opState: AccountOpState | null | undefined): boolean {
  return Boolean(
    opState &&
      !opState.runningOpKey &&
      opState.resultSuccess === false &&
      opState.resultErrorCode === 'cancelled',
  )
}

const MANUAL_INTERVENTION_ERROR_CODES = new Set([
  'captcha_required',
  'manual_verification_required',
  'login_rejected',
  'home_address_preflight_failed',
])

const ERROR_CODE_LABELS: Record<string, string> = {
  captcha_required: '人机验证',
  manual_verification_required: '需人工确认',
  invalid_credentials: '凭据异常',
  login_rejected: '登录受限',
  account_abandoned: '废弃号',
  home_address_preflight_failed: '住址检查失败',
  cookies_expired: '登录态失效',
  no_google_one_subscription: '未订阅 Google One',
  browser_pool_full: '浏览器并发已满',
  memory_pressure: '容器内存告急',
  network_error: '网络异常',
  cancelled: '已取消',
}

export function createAccountOpState(runningOpKey: string | null = null): AccountOpState {
  return {
    runningOpKey,
    lastOpKey: runningOpKey,
    steps: [],
    resultMsg: '',
    resultSuccess: null,
    resultErrorCode: null,
    resultExtra: null,
  }
}

export function mergeAutomationStep(steps: StepMsg[], step: StepMsg): StepMsg[] {
  const nextSteps = [...steps]
  if (step.status === 'running') {
    nextSteps.push(step)
    return nextSteps
  }
  let idx = -1
  if (step.step !== undefined) {
    for (let j = nextSteps.length - 1; j >= 0; j--) {
      if (nextSteps[j].step === step.step) {
        idx = j
        break
      }
    }
  } else {
    for (let j = nextSteps.length - 1; j >= 0; j--) {
      const existing = nextSteps[j]
      if (
        existing.step === undefined &&
        existing.name === step.name &&
        existing.status === 'running'
      ) {
        idx = j
        break
      }
    }
  }
  if (idx >= 0) nextSteps[idx] = step
  else nextSteps.push(step)
  return nextSteps
}

export function jobSnapshotToOpState(job: AutomationJobSnapshot): AccountOpState {
  const isActive = isAutomationJobActive(job.status)
  const isQueued = job.status === 'queued'
  const opKey = job.op_key || job.action
  const result = job.result
  const resultSuccess = isActive
    ? null
    : result
      ? result.type === 'error'
        ? false
        : (result.success ?? false)
      : job.status === 'completed'
  const state: AccountOpState = {
    runningOpKey: isActive ? opKey : null,
    lastOpKey: opKey,
    cancelling: isActive ? Boolean(job.cancelling) : false,
    steps: Array.isArray(job.steps) ? job.steps : [],
    resultMsg: isActive ? '' : (result?.message ?? ''),
    resultSuccess,
    resultErrorCode: isActive ? null : (result?.error_code ?? null),
    resultExtra: isActive ? null : (result?.extra ?? null),
  }
  if (isQueued) {
    state.queued = true
  }
  return state
}

export function needsManualDesktopIntervention(opState: AccountOpState | null): boolean {
  if (!opState || opState.resultSuccess !== false) {
    return false
  }
  // 废弃号必须立即终止，即使旧服务端结果误带了 needs_manual 也不能展示人工接管入口。
  if (opState.resultErrorCode === 'account_abandoned') {
    return false
  }
  if (opState.resultExtra?.needs_manual) {
    return true
  }
  return Boolean(opState.resultErrorCode && MANUAL_INTERVENTION_ERROR_CODES.has(opState.resultErrorCode))
}

export function formatAutomationErrorBadge(errorCode: string | null | undefined): string | null {
  if (!errorCode) return null
  return ERROR_CODE_LABELS[errorCode] ?? null
}

export function updateAccountOpState(
  previous: Record<number, AccountOpState>,
  accountId: number,
  patch: Partial<AccountOpState>,
): Record<number, AccountOpState> {
  return {
    ...previous,
    [accountId]: {
      ...(previous[accountId] ?? createAccountOpState()),
      ...patch,
    },
  }
}

export function removeAccountOpState(
  previous: Record<number, AccountOpState>,
  accountId: number,
): Record<number, AccountOpState> {
  if (!(accountId in previous)) {
    return previous
  }
  const next = { ...previous }
  delete next[accountId]
  return next
}

const HTTP_ONLY_OP_KEYS = new Set([
  'family-discover',
  'family-swap',
  'family-share-one',
])

export function shouldClearOpStateOnBrowserStop(
  opState: AccountOpState | null | undefined,
): boolean {
  if (!opState) {
    return false
  }
  if (opState.runningOpKey && HTTP_ONLY_OP_KEYS.has(opState.runningOpKey)) {
    return false
  }
  return true
}
