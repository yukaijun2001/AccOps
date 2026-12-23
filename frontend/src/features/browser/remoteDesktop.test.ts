import { describe, expect, it } from 'vitest'

import type { PasswordBatchItem } from '@/api/automation'
import type { BrowserPageState } from '@/api/browser'

import {
  buildPasswordBatchRemoteDesktopTarget,
  getPageStateStageTone,
  mapOpKeyToResumeAction,
  resolveEffectiveResumeAction,
  resolveRemoteDesktopResumeLabel,
  resolveShortResumeLabel,
} from './remoteDesktop'

const SAMPLE_ITEM: PasswordBatchItem = {
  account_id: 15,
  email: 'test.user@gmail.com',
  status: 'failed',
  new_password: '',
  password_length: 0,
  message: '触发 Google reCAPTCHA 人机验证',
  error_code: 'captcha_required',
  needs_manual: true,
  current_url: 'https://accounts.google.com/v3/signin/challenge/recaptcha',
  profile_id: 101,
  browser_running: true,
  steps: [],
  started_at: 1,
  finished_at: 2,
  duration_ms: 1000,
}

describe('remoteDesktop helpers', () => {
  it('默认及登录场景显示继续登录按钮文案', () => {
    expect(resolveRemoteDesktopResumeLabel(null)).toBe('我已完成验证，继续登录')
    expect(resolveRemoteDesktopResumeLabel({ accountId: 1, resumeAction: 'login' })).toBe(
      '我已完成验证，继续登录',
    )
  })

  it('改密抽屉打开远程桌面时携带 batchId 与继续改密上下文', () => {
    const target = buildPasswordBatchRemoteDesktopTarget(SAMPLE_ITEM, { batch_id: 'batch-abc' }, 88)
    expect(target.accountId).toBe(15)
    expect(target.profileId).toBe(101)
    expect(target.resumeAction).toBe('password-change')
    expect(target.passwordBatchId).toBe('batch-abc')
    expect(resolveRemoteDesktopResumeLabel(target)).toBe('我已完成验证，继续改密')
    expect(target.hint).toContain('我已完成验证，继续改密')
    expect(target.hint).toContain('触发 Google reCAPTCHA 人机验证')
  })

  it('无关联批次时回退为普通登录且复用 fallbackProfileId', () => {
    const target = buildPasswordBatchRemoteDesktopTarget(
      { ...SAMPLE_ITEM, profile_id: null },
      null,
      88,
    )
    expect(target.profileId).toBe(88)
    expect(target.resumeAction).toBe('login')
    expect(target.passwordBatchId).toBeNull()
    expect(resolveRemoteDesktopResumeLabel(target)).toBe('我已完成验证，继续登录')
  })

  it('实时识别到改美区流程时自动覆盖默认登录动作为继续改美区', () => {
    const livePaymentsPwd: BrowserPageState = {
      running: true,
      profile_id: 18,
      account_id: 18,
      tab_count: 1,
      active_url: 'https://accounts.google.com/v3/signin/challenge/pwd',
      active_title: 'Sign in',
      flow: 'payments_country',
      flow_label: '改美区流程',
      stage: 'password',
      stage_label: '密码验证页',
      needs_manual: false,
      can_auto_resume: true,
      recommended_action: 'payments-country',
      recommended_label: '我已完成验证，继续改美区',
      summary: '已识别当前处于「改美区流程 · 密码验证页」',
      last_action: 'payments-country',
      tabs: [],
    }

    const genericTarget = { accountId: 18, resumeAction: 'login' as const }
    expect(resolveEffectiveResumeAction(genericTarget, livePaymentsPwd)).toBe('payments-country')
    expect(resolveRemoteDesktopResumeLabel(genericTarget, livePaymentsPwd)).toBe(
      '我已完成验证，继续改美区',
    )
    expect(getPageStateStageTone(livePaymentsPwd)).toBe('success')
  })

  it('改密弹窗处于初始登录页时保留改密续跑上下文，不退化为普通登录', () => {
    const liveLoginStage: BrowserPageState = {
      running: true,
      profile_id: 15,
      account_id: 15,
      tab_count: 1,
      active_url: 'https://accounts.google.com/v3/signin/challenge/recaptcha',
      active_title: 'Verify',
      flow: 'login',
      flow_label: 'Google 登录流程',
      stage: 'recaptcha',
      stage_label: '人机验证 (reCAPTCHA)',
      needs_manual: true,
      can_auto_resume: false,
      recommended_action: 'login',
      recommended_label: '我已完成验证，继续登录',
      summary: '当前处于人机验证',
      last_action: 'change-password',
      tabs: [],
    }

    const target = buildPasswordBatchRemoteDesktopTarget(SAMPLE_ITEM, { batch_id: 'batch-1' })
    expect(resolveEffectiveResumeAction(target, liveLoginStage)).toBe('password-change')
    expect(resolveRemoteDesktopResumeLabel(target, liveLoginStage)).toBe('我已完成验证，继续改密')
    expect(getPageStateStageTone(liveLoginStage)).toBe('warning')
  })

  it('opKey 映射与短按钮文案覆盖改美区/改密/OAuth/登录', () => {
    expect(mapOpKeyToResumeAction('payments-country')).toBe('payments-country')
    expect(mapOpKeyToResumeAction('change-password')).toBe('password-change')
    expect(mapOpKeyToResumeAction('oauth')).toBe('oauth')
    expect(mapOpKeyToResumeAction('login')).toBe('login')
    expect(mapOpKeyToResumeAction('family-invite')).toBeUndefined()

    expect(resolveShortResumeLabel('payments-country', true)).toBe('继续改美区')
    expect(resolveShortResumeLabel('payments-country', false)).toBe('重试改美区')
    expect(resolveShortResumeLabel('password-change', true)).toBe('继续改密')
    expect(resolveShortResumeLabel('oauth', true)).toBe('继续 OAuth')
    expect(resolveShortResumeLabel('login', false)).toBe('重试登录')
    expect(getPageStateStageTone(null)).toBe('default')
  })
})
