import type {
  DeviceSignoutBatchItem,
  DeviceSignoutBatchSnapshot,
  PasswordBatchItem,
  PasswordBatchSnapshot,
} from '@/api/automation'
import type { BrowserPageState } from '@/api/browser'

export type RemoteDesktopResumeAction =
  | 'login'
  | 'payments-country'
  | 'payments-close-profile'
  | 'password-change'
  | 'oauth'
  | 'rebind-2fa'
  | 'signout-others'

export type PageStateStageTone = 'warning' | 'success' | 'processing' | 'default'

export interface RemoteDesktopTarget {
  accountId?: number | null
  profileId?: number | null
  email?: string | null
  hint?: string | null
  resumeAction?: RemoteDesktopResumeAction
  resumeLabel?: string | null
  passwordBatchId?: string | null
  signoutBatchId?: string | null
}

const RESUME_ACTION_LABELS: Record<RemoteDesktopResumeAction, string> = {
  login: '我已完成验证，继续登录',
  'payments-country': '我已完成验证，继续改美区',
  'payments-close-profile': '我已完成验证，继续关闭支付资料',
  'password-change': '我已完成验证，继续改密',
  oauth: '我已完成验证，继续 OAuth',
  'rebind-2fa': '我已完成验证，继续换绑 2FA',
  'signout-others': '我已完成验证，继续登出其他设备',
}

const AUTO_RESUME_READY_STAGES = new Set([
  'password',
  'totp',
  'challenge_select',
  'payments_settings',
  'payments_reauth',
  'payments_close_profile',
  'payments_add_card',
  'ads_cancel',
  'password_form',
  'authenticator',
  'security_hub',
  'oauth_consent',
  'ready',
])

export function isResumeAction(value: string | null | undefined): value is RemoteDesktopResumeAction {
  return (
    value === 'login' ||
    value === 'payments-country' ||
    value === 'payments-close-profile' ||
    value === 'password-change' ||
    value === 'oauth' ||
    value === 'rebind-2fa' ||
    value === 'signout-others'
  )
}

export function mapOpKeyToResumeAction(
  opKey: string | null | undefined,
): RemoteDesktopResumeAction | undefined {
  const key = (opKey || '').trim().toLowerCase()
  if (key === 'payments-country' || key === 'payments_country') return 'payments-country'
  if (
    key === 'payments-close-profile' ||
    key === 'payments_close_profile' ||
    key === 'paymentscloseprofile'
  ) {
    return 'payments-close-profile'
  }
  if (key === 'change-password' || key === 'password-change' || key === 'password_change') {
    return 'password-change'
  }
  if (key === 'oauth') return 'oauth'
  if (key === 'rebind-2fa' || key === 'rebind_2fa' || key === 'rebind2fa') return 'rebind-2fa'
  if (key === 'signout-others' || key === 'signout_others' || key === 'signoutothers') return 'signout-others'
  if (key === 'login') return 'login'
  return undefined
}

export function resolveEffectiveResumeAction(
  target: RemoteDesktopTarget | null,
  pageState?: BrowserPageState | null,
): RemoteDesktopResumeAction {
  if (pageState?.running) {
    const lastAction = (pageState.last_action || '').trim().toLowerCase()
    if (
      pageState.recommended_action === 'payments-close-profile' ||
      lastAction === 'payments-close-profile' ||
      lastAction === 'payments_close_profile' ||
      pageState.flow === 'payments_close_profile' ||
      pageState.flow === 'payments-close-profile'
    ) {
      return 'payments-close-profile'
    }
    if (pageState.flow === 'payments_country') return 'payments-country'
    if (pageState.flow === 'password_change') return 'password-change'
    if (pageState.flow === 'oauth') return 'oauth'
    if (pageState.flow === 'totp_rebind') return 'rebind-2fa'
    if (pageState.flow === 'device_signout') return 'signout-others'
  }

  if (
    target?.resumeAction === 'payments-country' ||
    target?.resumeAction === 'payments-close-profile' ||
    target?.resumeAction === 'password-change' ||
    target?.resumeAction === 'oauth' ||
    target?.resumeAction === 'rebind-2fa' ||
    target?.resumeAction === 'signout-others'
  ) {
    return target.resumeAction
  }

  if (pageState?.running && isResumeAction(pageState.recommended_action)) {
    return pageState.recommended_action
  }

  return target?.resumeAction ?? 'login'
}

export function resolveRemoteDesktopResumeLabel(
  target: RemoteDesktopTarget | null,
  pageState?: BrowserPageState | null,
): string {
  const effectiveAction = resolveEffectiveResumeAction(target, pageState)
  const targetAction = target?.resumeAction ?? 'login'
  if (target?.resumeLabel && target.resumeLabel.trim() && effectiveAction === targetAction) {
    return target.resumeLabel
  }
  return RESUME_ACTION_LABELS[effectiveAction]
}

export function resolveShortResumeLabel(
  action: RemoteDesktopResumeAction,
  isManualResume: boolean,
): string {
  if (action === 'payments-country') return isManualResume ? '继续改美区' : '重试改美区'
  if (action === 'payments-close-profile') {
    return isManualResume ? '继续关闭支付资料' : '重试关闭支付资料'
  }
  if (action === 'password-change') return isManualResume ? '继续改密' : '重试改密'
  if (action === 'oauth') return isManualResume ? '继续 OAuth' : '重试 OAuth'
  if (action === 'rebind-2fa') return isManualResume ? '继续换绑 2FA' : '重试换绑 2FA'
  if (action === 'signout-others') return isManualResume ? '继续登出其他设备' : '重试登出其他设备'
  return isManualResume ? '继续登录' : '重试登录'
}

export function getPageStateStageTone(pageState: BrowserPageState | null): PageStateStageTone {
  if (!pageState || !pageState.running || pageState.stage === 'blank') {
    return 'default'
  }
  if (pageState.needs_manual) {
    return 'warning'
  }
  if (pageState.can_auto_resume && AUTO_RESUME_READY_STAGES.has(pageState.stage)) {
    return 'success'
  }
  return 'processing'
}

export function buildPasswordBatchRemoteDesktopTarget(
  item: PasswordBatchItem,
  batch: Pick<PasswordBatchSnapshot, 'batch_id'> | null,
  fallbackProfileId: number | null = null,
): RemoteDesktopTarget {
  const isPasswordResume = Boolean(batch?.batch_id)
  const hint = isPasswordResume
    ? item.message
      ? `请在下方完成验证后，点击右侧「我已完成验证，继续改密」即可从当前页面继续修改密码。（上次提示：${item.message}）`
      : '请在下方完成验证后，点击右侧「我已完成验证，继续改密」即可从当前页面继续修改密码。'
    : item.message || null

  return {
    accountId: item.account_id,
    profileId: item.profile_id ?? fallbackProfileId,
    email: item.email,
    hint,
    resumeAction: isPasswordResume ? 'password-change' : 'login',
    resumeLabel: isPasswordResume ? '我已完成验证，继续改密' : '我已完成验证，继续登录',
    passwordBatchId: batch?.batch_id ?? null,
  }
}

export function buildDeviceSignoutBatchRemoteDesktopTarget(
  item: DeviceSignoutBatchItem,
  batch: Pick<DeviceSignoutBatchSnapshot, 'batch_id'> | null,
  fallbackProfileId: number | null = null,
): RemoteDesktopTarget {
  const hint = item.message
    ? `请在下方完成验证后，点击「我已完成验证，继续登出其他设备」从当前页面继续。（上次提示：${item.message}）`
    : '请在下方完成验证后，点击「我已完成验证，继续登出其他设备」从当前页面继续。'

  return {
    accountId: item.account_id,
    profileId: item.profile_id ?? fallbackProfileId,
    email: item.email,
    hint,
    resumeAction: 'signout-others',
    resumeLabel: '我已完成验证，继续登出其他设备',
    signoutBatchId: batch?.batch_id ?? null,
  }
}
