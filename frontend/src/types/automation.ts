/** 自动化结果附带的结构化上下文 */
export interface AutomationResultExtra {
  needs_manual?: boolean
  current_url?: string
  reason_code?: string
  [key: string]: unknown
}

/** 自动化 WebSocket 的消息结构 */
export type AutomationJobStatus = 'running' | 'completed' | 'failed' | 'cancelled'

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
  action?: string
  op_key?: string
  steps?: StepMsg[]
  result?: StepMsg | null
  started_at?: number
  finished_at?: number | null
}

/** 服务端托管的自动化任务快照 */
export interface AutomationJobSnapshot {
  job_id: string
  account_id: number
  action: string
  op_key: string
  status: AutomationJobStatus
  steps: StepMsg[]
  result: StepMsg | null
  started_at: number
  finished_at: number | null
}

/** 单个账号当前自动化操作的运行时状态（跨页面共享） */
export interface AccountOpState {
  runningOpKey: string | null
  lastOpKey: string | null
  steps: StepMsg[]
  resultMsg: string
  resultSuccess: boolean | null
  resultErrorCode: string | null
  resultExtra: AutomationResultExtra | null
}

const MANUAL_INTERVENTION_ERROR_CODES = new Set([
  'captcha_required',
  'manual_verification_required',
  'login_rejected',
])

const ERROR_CODE_LABELS: Record<string, string> = {
  captcha_required: '人机验证',
  manual_verification_required: '需人工确认',
  invalid_credentials: '凭据异常',
  login_rejected: '登录受限',
  cookies_expired: '登录态失效',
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
  const isRunning = job.status === 'running'
  const opKey = job.op_key || job.action
  const result = job.result
  const resultSuccess = isRunning
    ? null
    : result
      ? result.type === 'error'
        ? false
        : (result.success ?? false)
      : job.status === 'completed'
  return {
    runningOpKey: isRunning ? opKey : null,
    lastOpKey: opKey,
    steps: Array.isArray(job.steps) ? job.steps : [],
    resultMsg: isRunning ? '' : (result?.message ?? ''),
    resultSuccess,
    resultErrorCode: isRunning ? null : (result?.error_code ?? null),
    resultExtra: isRunning ? null : (result?.extra ?? null),
  }
}

export function needsManualDesktopIntervention(opState: AccountOpState | null): boolean {
  if (!opState || opState.resultSuccess !== false) {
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
