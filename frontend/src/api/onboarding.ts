/** 新手引导与环境自检 API */
import client, { API_PREFIX } from './client'

export interface OnboardingStep {
  key: 'env_check' | 'import_accounts' | 'login_cookies' | 'check_region' | 'create_group' | string
  title: string
  description: string
  done: boolean
  action_label: string
  action_type: 'self_check' | 'navigate' | string
  target_path?: string
  detail: string
}

export interface OnboardingOptionalConfig {
  key: string
  title: string
  configured: boolean
  hint: string
  target_path: string
}

export interface OnboardingState {
  dismissed: boolean
  should_show_banner: boolean
  all_completed: boolean
  completed_count: number
  total_steps: number
  env_verified_at: string | null
  docker: boolean
  metrics: {
    accounts_total: number
    cookies_ready_count: number
    region_confirmed_count: number
    groups_total: number
  }
  steps: OnboardingStep[]
  optional_configs: OnboardingOptionalConfig[]
}

export interface SelfCheckItem {
  key: string
  label: string
  status: 'ok' | 'warn' | 'error' | string
  latency_ms: number | null
  message: string
  suggestion: string
}

export interface SelfCheckResult {
  ok: boolean
  checked_at: string
  summary: string
  checks: SelfCheckItem[]
  onboarding: OnboardingState
}

export const getOnboardingState = () =>
  client.get<OnboardingState>(`${API_PREFIX}/onboarding`)

export const runOnboardingSelfCheck = () =>
  client.post<SelfCheckResult>(`${API_PREFIX}/onboarding/self-check`)

export const updateOnboardingState = (dismissed: boolean) =>
  client.put<OnboardingState>(`${API_PREFIX}/onboarding/state`, { dismissed })
