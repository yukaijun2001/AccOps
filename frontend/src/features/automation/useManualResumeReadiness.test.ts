import { describe, expect, it } from 'vitest'

import type { BrowserPageState } from '@/api/browser'

import { isManualPageReady } from './useManualResumeReadiness'

function pageState(overrides: Partial<BrowserPageState> = {}): BrowserPageState {
  return {
    running: true,
    profile_id: 85,
    account_id: 99,
    tab_count: 1,
    active_url: 'https://myaccount.google.com/personal-info',
    active_title: 'Personal info',
    flow: 'logged_in',
    flow_label: '已登录',
    stage: 'ready',
    stage_label: '已登录就绪',
    needs_manual: false,
    can_auto_resume: true,
    recommended_action: null,
    recommended_label: '',
    summary: '浏览器已处于已登录状态',
    last_action: 'change-password',
    tabs: [],
    ...overrides,
  }
}

describe('isManualPageReady', () => {
  it('marks an already logged-in personal-info page as ready for password retry', () => {
    expect(isManualPageReady(pageState(), 'password-change')).toBe(true)
  })

  it('keeps a real challenge page in manual-verification state', () => {
    expect(isManualPageReady(pageState({
      flow: 'login',
      stage: 'recaptcha',
      needs_manual: true,
      can_auto_resume: false,
    }), 'password-change')).toBe(false)
  })

  it('does not treat an abandoned account as ready', () => {
    expect(isManualPageReady(pageState({
      flow: 'abandoned',
      stage: 'ready',
    }), 'password-change')).toBe(false)
  })

  it('recognizes a stopped browser as not ready', () => {
    expect(isManualPageReady(pageState({ running: false }), 'signout-others')).toBe(false)
  })
})
