import { describe, expect, it } from 'vitest'

import type { OnboardingState } from '@/api/onboarding'
import {
  getNextRecommendedStep,
  getOnboardingPercent,
  IMPORT_FORMAT_SAMPLE,
  NOVICE_FAQ_ITEMS,
} from './onboardingUtils'

function makeState(overrides: Partial<OnboardingState> = {}): OnboardingState {
  return {
    dismissed: false,
    should_show_banner: true,
    all_completed: false,
    completed_count: 1,
    total_steps: 5,
    env_verified_at: '2026-04-01T10:00:00Z',
    docker: true,
    metrics: {
      accounts_total: 0,
      cookies_ready_count: 0,
      region_confirmed_count: 0,
      groups_total: 0,
    },
    steps: [
      {
        key: 'env_check',
        title: '检查环境',
        description: '',
        done: true,
        action_label: '一键检测',
        action_type: 'self_check',
        detail: '',
      },
      {
        key: 'import_accounts',
        title: '导入账号',
        description: '',
        done: false,
        action_label: '去导入',
        action_type: 'navigate',
        target_path: '/accounts?action=import',
        detail: '',
      },
    ],
    optional_configs: [],
    ...overrides,
  }
}

describe('onboardingUtils', () => {
  it('computes onboarding progress percentage safely', () => {
    expect(getOnboardingPercent(null)).toBe(0)
    expect(getOnboardingPercent(makeState({ completed_count: 0, total_steps: 5 }))).toBe(0)
    expect(getOnboardingPercent(makeState({ completed_count: 2, total_steps: 5 }))).toBe(40)
    expect(getOnboardingPercent(makeState({ completed_count: 5, total_steps: 5 }))).toBe(100)
  })

  it('picks the first incomplete step as next recommended action', () => {
    const next = getNextRecommendedStep(makeState())
    expect(next?.key).toBe('import_accounts')

    const allDone = makeState({
      steps: [
        {
          key: 'env_check',
          title: '检查环境',
          description: '',
          done: true,
          action_label: '一键检测',
          action_type: 'self_check',
          detail: '',
        },
      ],
    })
    expect(getNextRecommendedStep(allDone)).toBeNull()
  })

  it('provides sanitized sample format and novice FAQs', () => {
    expect(IMPORT_FORMAT_SAMPLE).toContain('@example.com')
    expect(NOVICE_FAQ_ITEMS.length).toBeGreaterThanOrEqual(5)
  })
})
