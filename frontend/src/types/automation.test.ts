import { describe, expect, it } from 'vitest'

import {
  createAccountOpState,
  formatAutomationErrorBadge,
  jobSnapshotToOpState,
  mergeAutomationStep,
  needsManualDesktopIntervention,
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
  })

  it('formats known error badges and ignores unknown codes', () => {
    expect(formatAutomationErrorBadge('captcha_required')).toBe('人机验证')
    expect(formatAutomationErrorBadge('invalid_credentials')).toBe('凭据异常')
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
  })
})
