import type { AccountOpState, StepMsg } from '@/types/automation'
import {
  isAccountOpCancelled,
  isAccountOpCancelling,
  isAccountOpQueued,
} from '@/types/automation'

/** 自动化操作 op_key → 中文展示名（未知 key 回退为原始 key）。 */
export const ACCOUNT_OP_LABELS: Record<string, string> = {
  login: '登录',
  'payments-country': '改美区',
  'payments-close-profile': '关闭支付资料',
  oauth: 'OAuth 授权',
  'phone-verify': '手机验证',
  'change-password': '修改密码',
  'password-change': '修改密码',
  'rebind-2fa': '换绑 2FA',
  'signout-others': '登出其他设备',
  'family-discover': '同步家庭组',
  'family-create': '建立家庭组',
  'family-invite': '邀请成员',
  'family-batch-invite': '批量邀请',
  'family-accept': '接受邀请',
  'family-remove': '移除成员',
  'family-batch-remove': '批量移除',
  'family-leave': '退出家庭组',
  'family-swap': '换号',
  'family-share-one': '共享 Google One',
}

export function getOperationLabel(opKey: string | null | undefined): string {
  if (!opKey) return '操作'
  return ACCOUNT_OP_LABELS[opKey] ?? opKey
}

export type AccountOpPhase =
  | 'idle'
  | 'queued'
  | 'running'
  | 'cancelling'
  | 'success'
  | 'failed'
  | 'cancelled'

export interface AccountOpProgressSummary {
  phase: AccountOpPhase
  opKey: string | null
  label: string
  headline: string
  detail: string
  activeStep: StepMsg | null
  stepCount: number
}

/** 取当前正在执行的步骤；没有 running 步骤时回退到最后一条步骤。 */
export function findActiveStep(steps: StepMsg[]): StepMsg | null {
  for (let index = steps.length - 1; index >= 0; index -= 1) {
    const step = steps[index]
    if (step?.status === 'running') {
      return step
    }
  }
  return steps.length > 0 ? (steps[steps.length - 1] ?? null) : null
}

export function summarizeStepLine(step: StepMsg): string {
  const name = step.name?.trim() ?? ''
  const message = step.message?.trim() ?? ''
  if (name && message) return `${name} · ${message}`
  return name || message
}

/**
 * 把单个账号的运行时状态压缩成账号列表「进展」列可直接展示的摘要。
 * 无任何可展示内容时返回 null。
 */
export function summarizeAccountOpState(
  opState: AccountOpState | null | undefined,
): AccountOpProgressSummary | null {
  if (!opState) return null
  const opKey = opState.runningOpKey ?? opState.lastOpKey
  const hasContent = Boolean(opKey || opState.steps.length > 0 || opState.resultMsg)
  if (!hasContent) return null
  const label = getOperationLabel(opKey)
  const stepCount = opState.steps.length

  if (opState.runningOpKey) {
    if (isAccountOpCancelling(opState)) {
      return {
        phase: 'cancelling',
        opKey,
        label,
        headline: `${label}取消中`,
        detail: '正在停止任务…',
        activeStep: null,
        stepCount,
      }
    }
    if (isAccountOpQueued(opState)) {
      return {
        phase: 'queued',
        opKey,
        label,
        headline: `${label}排队中`,
        detail: '等待空闲槽位…',
        activeStep: null,
        stepCount,
      }
    }
    const activeStep = findActiveStep(opState.steps)
    const detail =
      activeStep?.name?.trim() || activeStep?.message?.trim() || '等待执行…'
    return {
      phase: 'running',
      opKey,
      label,
      headline: `${label}中`,
      detail,
      activeStep,
      stepCount,
    }
  }

  if (opState.resultSuccess === false) {
    if (isAccountOpCancelled(opState)) {
      return {
        phase: 'cancelled',
        opKey,
        label,
        headline: `${label}已取消`,
        detail: opState.resultMsg || '任务已取消',
        activeStep: null,
        stepCount,
      }
    }
    return {
      phase: 'failed',
      opKey,
      label,
      headline: `${label}失败`,
      detail: opState.resultMsg || '操作失败',
      activeStep: null,
      stepCount,
    }
  }

  if (opState.resultSuccess === true) {
    return {
      phase: 'success',
      opKey,
      label,
      headline: `${label}成功`,
      detail: opState.resultMsg || '',
      activeStep: null,
      stepCount,
    }
  }

  return {
    phase: 'idle',
    opKey,
    label,
    headline: '',
    detail: '',
    activeStep: null,
    stepCount,
  }
}
