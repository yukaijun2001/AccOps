import { describe, expect, it } from 'vitest'

import {
  createAccountOpState,
  formatAutomationErrorBadge,
  isAccountOpCancelled,
  isAccountOpCancelling,
  isAccountOpQueued,
  isAutomationJobActive,
  jobSnapshotToOpState,
  mergeAutomationStep,
  needsManualDesktopIntervention,
  removeAccountOpState,
  shouldClearOpStateOnBrowserStop,
  updateAccountOpState,
  type AutomationJobSnapshot,
} from './automation'

describe('automation state helpers', () => {
  it('initializes AccountOpState with empty result metadata', () => {
    const state = createAccountOpState('login')
    expect(state.runningOpKey).toBe('login')
    expect(state.lastOpKey).toBe('login')
    expect(state.resultErrorCode).toBeNull()
    expect(state.resultExtra).toBeNull()
  })

  it('merges result metadata via updateAccountOpState', () => {
    const initial = { 7: createAccountOpState('login') }
    const updated = updateAccountOpState(initial, 7, {
      runningOpKey: null,
      resultSuccess: false,
      resultMsg: 'Google 触发了 reCAPTCHA 人机验证',
      resultErrorCode: 'captcha_required',
      resultExtra: {
        needs_manual: true,
        current_url: 'https://accounts.google.com/v3/signin/challenge/recaptcha',
      },
    })

    expect(updated[7].lastOpKey).toBe('login')
    expect(updated[7].resultErrorCode).toBe('captcha_required')
    expect(updated[7].resultExtra?.needs_manual).toBe(true)
    expect(needsManualDesktopIntervention(updated[7])).toBe(true)
  })

  it('identifies manual intervention states accurately', () => {
    expect(needsManualDesktopIntervention(null)).toBe(false)
    expect(
      needsManualDesktopIntervention({
        ...createAccountOpState(null),
        resultSuccess: true,
        resultErrorCode: 'captcha_required',
      }),
    ).toBe(false)
    expect(
      needsManualDesktopIntervention({
        ...createAccountOpState(null),
        resultSuccess: false,
        resultErrorCode: 'invalid_credentials',
      }),
    ).toBe(false)
    expect(
      needsManualDesktopIntervention({
        ...createAccountOpState(null),
        resultSuccess: false,
        resultErrorCode: 'manual_verification_required',
      }),
    ).toBe(true)
    expect(
      needsManualDesktopIntervention({
        ...createAccountOpState(null),
        resultSuccess: false,
        resultExtra: { needs_manual: true },
      }),
    ).toBe(true)
    expect(
      needsManualDesktopIntervention({
        ...createAccountOpState(null),
        resultSuccess: false,
        resultErrorCode: 'account_abandoned',
        resultExtra: { needs_manual: true, resume_action: 'login' },
      }),
    ).toBe(false)
  })

  it('formats known error badges and ignores unknown codes', () => {
    expect(formatAutomationErrorBadge('captcha_required')).toBe('人机验证')
    expect(formatAutomationErrorBadge('home_address_preflight_failed')).toBe('住址检查失败')
    expect(formatAutomationErrorBadge('invalid_credentials')).toBe('凭据异常')
    expect(formatAutomationErrorBadge('account_abandoned')).toBe('废弃号')
    expect(formatAutomationErrorBadge('cancelled')).toBe('已取消')
    expect(formatAutomationErrorBadge('unknown_code')).toBeNull()
    expect(formatAutomationErrorBadge(null)).toBeNull()
  })

  it('merges numbered and unnumbered steps without clobbering unrelated info steps', () => {
    let steps = mergeAutomationStep([], {
      type: 'step',
      step: 1,
      name: '打开页面',
      status: 'running',
    })
    steps = mergeAutomationStep(steps, {
      type: 'step',
      step: 1,
      name: '打开页面',
      status: 'ok',
      duration_ms: 120,
    })
    steps = mergeAutomationStep(steps, {
      type: 'step',
      name: '阶段一',
      status: 'info',
    })
    steps = mergeAutomationStep(steps, {
      type: 'step',
      name: '移除子号',
      status: 'running',
    })
    steps = mergeAutomationStep(steps, {
      type: 'step',
      name: '移除子号',
      status: 'ok',
    })
    expect(steps).toHaveLength(3)
    expect(steps[0].status).toBe('ok')
    expect(steps[1].name).toBe('阶段一')
    expect(steps[2].status).toBe('ok')
  })

  it('converts running and finished backend job snapshots to AccountOpState', () => {
    const runningSnapshot: AutomationJobSnapshot = {
      job_id: 'job-1',
      account_id: 12,
      action: 'payments-country',
      op_key: 'payments-country',
      status: 'running',
      steps: [{ type: 'step', step: 1, name: '检查当前地区', status: 'ok', message: '无 profile' }],
      result: null,
      started_at: 1000,
      finished_at: null,
    }
    const runningState = jobSnapshotToOpState(runningSnapshot)
    expect(runningState.runningOpKey).toBe('payments-country')
    expect(runningState.lastOpKey).toBe('payments-country')
    expect(runningState.steps).toHaveLength(1)
    expect(runningState.resultSuccess).toBeNull()

    const failedSnapshot: AutomationJobSnapshot = {
      ...runningSnapshot,
      status: 'failed',
      result: {
        type: 'result',
        success: false,
        message: '需要人工确认',
        error_code: 'captcha_required',
        extra: { needs_manual: true },
      },
      finished_at: 1020,
    }
    const failedState = jobSnapshotToOpState(failedSnapshot)
    expect(failedState.runningOpKey).toBeNull()
    expect(failedState.resultSuccess).toBe(false)
    expect(failedState.resultMsg).toBe('需要人工确认')
    expect(failedState.resultErrorCode).toBe('captcha_required')
    expect(needsManualDesktopIntervention(failedState)).toBe(true)
    expect(formatAutomationErrorBadge('cookies_expired')).toBe('登录态失效')
    expect(formatAutomationErrorBadge('no_google_one_subscription')).toBe('未订阅 Google One')
    expect(formatAutomationErrorBadge('browser_pool_full')).toBe('浏览器并发已满')
    expect(formatAutomationErrorBadge('memory_pressure')).toBe('容器内存告急')
    expect(formatAutomationErrorBadge('network_error')).toBe('网络异常')
  })

  it('treats queued job snapshots as active and preserves queued indicator', () => {
    expect(isAutomationJobActive('queued')).toBe(true)
    expect(isAutomationJobActive('running')).toBe(true)
    expect(isAutomationJobActive('completed')).toBe(false)
    expect(isAutomationJobActive('failed')).toBe(false)
    expect(isAutomationJobActive('cancelled')).toBe(false)
    expect(isAutomationJobActive(null)).toBe(false)

    const queuedSnapshot: AutomationJobSnapshot = {
      job_id: 'job-q-1',
      account_id: 21,
      action: 'login',
      op_key: 'login',
      slot_type: 'browser',
      status: 'queued',
      steps: [
        {
          type: 'step',
          name: '任务排队中',
          status: 'info',
          message: '当前浏览器并发已满 (3/3)，已进入队列等待...',
        },
      ],
      result: null,
      started_at: 2000,
      finished_at: null,
    }

    const queuedState = jobSnapshotToOpState(queuedSnapshot)
    expect(queuedState.runningOpKey).toBe('login')
    expect(queuedState.lastOpKey).toBe('login')
    expect(queuedState.resultSuccess).toBeNull()
    expect(queuedState.resultMsg).toBe('')
    expect(queuedState.queued).toBe(true)
    expect(isAccountOpQueued(queuedState)).toBe(true)

    const cancelledQueued = jobSnapshotToOpState({
      ...queuedSnapshot,
      status: 'cancelled',
      result: { type: 'result', success: false, error_code: 'cancelled', message: '操作已取消' },
      finished_at: 2005,
    })
    expect(cancelledQueued.runningOpKey).toBeNull()
    expect(cancelledQueued.resultSuccess).toBe(false)
    expect(cancelledQueued.resultMsg).toBe('操作已取消')
    expect(cancelledQueued.resultErrorCode).toBe('cancelled')
    expect(cancelledQueued.cancelling).toBe(false)
    expect(isAccountOpQueued(cancelledQueued)).toBe(false)
    expect(isAccountOpCancelling(cancelledQueued)).toBe(false)
    expect(isAccountOpCancelled(cancelledQueued)).toBe(true)
    expect(needsManualDesktopIntervention(cancelledQueued)).toBe(false)
  })

  it('maps cancelling state for active snapshots and clears it on terminal snapshots', () => {
    const cancellingRunningSnapshot: AutomationJobSnapshot = {
      job_id: 'job-cancel-1',
      account_id: 33,
      action: 'login',
      op_key: 'login',
      status: 'running',
      cancelling: true,
      steps: [
        {
          type: 'step',
          name: '取消操作',
          status: 'info',
          message: '正在取消...',
        },
      ],
      result: null,
      started_at: 3000,
      finished_at: null,
    }

    const cancellingState = jobSnapshotToOpState(cancellingRunningSnapshot)
    expect(cancellingState.runningOpKey).toBe('login')
    expect(cancellingState.cancelling).toBe(true)
    expect(isAccountOpCancelling(cancellingState)).toBe(true)
    expect(isAccountOpCancelled(cancellingState)).toBe(false)

    const activeNotCancelling = jobSnapshotToOpState({
      ...cancellingRunningSnapshot,
      cancelling: false,
    })
    expect(activeNotCancelling.cancelling).toBe(false)
    expect(isAccountOpCancelling(activeNotCancelling)).toBe(false)

    const terminalCancelled = jobSnapshotToOpState({
      ...cancellingRunningSnapshot,
      status: 'cancelled',
      cancelling: true,
      result: {
        type: 'result',
        success: false,
        error_code: 'cancelled',
        message: '操作已取消',
      },
      finished_at: 3010,
    })
    expect(terminalCancelled.runningOpKey).toBeNull()
    expect(terminalCancelled.cancelling).toBe(false)
    expect(terminalCancelled.resultErrorCode).toBe('cancelled')
    expect(isAccountOpCancelling(terminalCancelled)).toBe(false)
    expect(isAccountOpCancelled(terminalCancelled)).toBe(true)

    const terminalCompleted = jobSnapshotToOpState({
      ...cancellingRunningSnapshot,
      status: 'completed',
      cancelling: true,
      result: { type: 'result', success: true, message: '操作成功' },
      finished_at: 3010,
    })
    expect(terminalCompleted.cancelling).toBe(false)
    expect(isAccountOpCancelled(terminalCompleted)).toBe(false)
  })

  it('removes account op state cleanly and decides when browser stop clears logs', () => {
    const initial = {
      18: updateAccountOpState({}, 18, {
        runningOpKey: null,
        lastOpKey: 'payments-country',
        resultSuccess: false,
        resultMsg: 'Google 重验证触发人机验证',
        resultErrorCode: 'captcha_required',
      })[18],
      19: createAccountOpState('family-discover'),
    }

    expect(removeAccountOpState(initial, 999)).toBe(initial)

    const removed = removeAccountOpState(initial, 18)
    expect(removed[18]).toBeUndefined()
    expect(removed[19]).toBe(initial[19])

    expect(shouldClearOpStateOnBrowserStop(null)).toBe(false)
    expect(shouldClearOpStateOnBrowserStop(initial[18])).toBe(true)
    expect(shouldClearOpStateOnBrowserStop(createAccountOpState('payments-country'))).toBe(true)
    expect(shouldClearOpStateOnBrowserStop(initial[19])).toBe(false)
    expect(
      shouldClearOpStateOnBrowserStop({
        ...initial[19],
        runningOpKey: null,
        resultSuccess: true,
      }),
    ).toBe(true)
  })
})
