import { describe, expect, it } from 'vitest'

import type { PasswordBatchItem } from '@/api/automation'
import {
  PASSWORD_DEFAULT_LENGTH,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  buildNewPasswordTooltip,
  clampPasswordLength,
  formatPasswordChangedTime,
  formatSuccessfulPasswordsTxt,
  generateRandomPassword,
  isAlphanumericPassword,
  validateCustomPassword,
} from './passwordUtils'
import { createAccountTableColumns } from '@/features/accountsTableColumns'
import { maskSecret } from '@/utils/mask'
import { AccountStatusSelect } from '@/components/AccountStatusSelect'
import { ACCOUNT_STATUS_OPTIONS, getAccountStatusMeta } from '@/constants/accountStatus'

describe('passwordUtils', () => {
  it('generates alphanumeric passwords with uppercase, lowercase and digits across valid lengths', () => {
    for (const length of [PASSWORD_MIN_LENGTH, 12, PASSWORD_DEFAULT_LENGTH, 24, PASSWORD_MAX_LENGTH]) {
      for (let i = 0; i < 20; i++) {
        const pwd = generateRandomPassword(length)
        expect(pwd).toHaveLength(length)
        expect(isAlphanumericPassword(pwd)).toBe(true)
        expect(/[A-Z]/.test(pwd)).toBe(true)
        expect(/[a-z]/.test(pwd)).toBe(true)
        expect(/[0-9]/.test(pwd)).toBe(true)
      }
    }
  })

  it('rejects out-of-range lengths and clamps cleanly', () => {
    expect(() => generateRandomPassword(7)).toThrow()
    expect(() => generateRandomPassword(65)).toThrow()
    expect(clampPasswordLength(4)).toBe(PASSWORD_MIN_LENGTH)
    expect(clampPasswordLength(120)).toBe(PASSWORD_MAX_LENGTH)
    expect(clampPasswordLength(18.6)).toBe(19)
  })

  it('validates custom passwords accurately', () => {
    expect(validateCustomPassword('')).toEqual({ ok: false, message: '请输入新密码' })
    expect(validateCustomPassword('Ab12345')).toEqual({
      ok: false,
      message: '新密码至少需要 8 位字符',
    })
    expect(validateCustomPassword(' Ab123456')).toEqual({
      ok: false,
      message: '新密码首尾不能包含空格',
    })
    expect(validateCustomPassword('密码123456')).toEqual({
      ok: false,
      message: '新密码仅支持可见 ASCII 字符',
    })
    expect(validateCustomPassword('SamePass123', 'SamePass123')).toEqual({
      ok: false,
      message: '新密码不能与当前密码相同',
    })
    expect(validateCustomPassword('{{SECRET_t846u11z}}', 'OldPass123')).toEqual({
      ok: true,
      value: '{{SECRET_t846u11z}}',
    })
  })

  it('formats only succeeded items for copy/export', () => {
    const items: PasswordBatchItem[] = [
      {
        account_id: 1,
        email: 'ok1@gmail.com',
        status: 'success',
        new_password: '{{SECRET_x139v2i6}}',
        password_length: 12,
        message: 'ok',
        error_code: null,
        needs_manual: false,
        current_url: '',
        profile_id: 10,
        browser_running: false,
        steps: [],
        started_at: 1,
        finished_at: 2,
        duration_ms: 1000,
      },
      {
        account_id: 2,
        email: 'fail@gmail.com',
        status: 'failed',
        new_password: '',
        password_length: 0,
        message: 'failed',
        error_code: 'captcha_required',
        needs_manual: true,
        current_url: '',
        profile_id: 11,
        browser_running: true,
        steps: [],
        started_at: 2,
        finished_at: 3,
        duration_ms: 1000,
      },
    ]

    expect(formatSuccessfulPasswordsTxt(items)).toBe('ok1@gmail.com----{{SECRET_x139v2i6}}')
  })

  it('formats password changed timestamp and builds tooltip text', () => {
    expect(formatPasswordChangedTime(null)).toBe('')
    expect(formatPasswordChangedTime('not-a-date')).toBe('')
    const formatted = formatPasswordChangedTime('2026-12-22T08:30:00Z')
    expect(formatted).toMatch(/\d{2}\/\d{2} \d{2}:\d{2}/)

    expect(buildNewPasswordTooltip(null, false)).toBe('点击复制新密码')
    expect(buildNewPasswordTooltip(null, true)).toBe('点击复制真实新密码')
    expect(buildNewPasswordTooltip('2026-12-22T08:30:00Z', false)).toContain('点击复制新密码 · 修改于 ')
  })

  it('masks secret text consistently', () => {
    expect(maskSecret('')).toBe('')
    expect(maskSecret('Ab12')).toBe('••••••')
    expect(maskSecret('Ab123456')).toBe('••••••••')
    expect(maskSecret('Ab1234567890123456')).toBe('••••••••••••')
  })

  it('places the new password column right after email in account table columns', () => {
    const noop = () => {}
    const columns = createAccountTableColumns({
      browserLoading: new Set(),
      browserRunning: new Set(),
      passwordRunning: new Set(),
      regionLoading: new Set(),
      rechargeLoading: new Set(),
      shareGoogleOneRunning: new Set(),
      statusUpdating: new Set(),
      loginFailHints: {},
      opStates: {},
      masked: false,
      onChangePassword: noop,
      onCheckRegion: noop,
      onCheckRecharge: noop,
      onCopyFullAccount: noop,
      onCopyText: noop,
      onCopyTotpCode: noop,
      onDelete: noop,
      onEdit: noop,
      onExportAccount: noop,
      onFilterFamilyGroup: noop,
      onLaunchAndLogin: noop,
      onNavigateFamilyGroup: noop,
      onOpenOperationLog: noop,
      onOpenRemoteDesktop: noop,
      onRebind2FA: noop,
      onSignoutOtherDevices: noop,
      onShareGoogleOne: noop,
      onStatusChange: noop,
      onStopBrowser: noop,
    })
    const keys = columns.map((c) => c.key)
    expect(keys[0]).toBe('email')
    expect(keys[1]).toBe('new_password')
    expect(columns[1].title).toBe('新密码')
    expect(keys[2]).toBe('new_totp_secret')
    expect((columns[2] as { dataIndex?: unknown }).dataIndex).toBe('new_totp_secret')
    expect(keys).toContain('progress')
  })

  it('renders the account status column as a manual dropdown', () => {
    const noop = () => {}
    const columns = createAccountTableColumns({
      browserLoading: new Set(),
      browserRunning: new Set(),
      passwordRunning: new Set(),
      regionLoading: new Set(),
      rechargeLoading: new Set(),
      shareGoogleOneRunning: new Set(),
      statusUpdating: new Set(),
      loginFailHints: {},
      opStates: {},
      masked: false,
      onChangePassword: noop,
      onCheckRegion: noop,
      onCheckRecharge: noop,
      onCopyFullAccount: noop,
      onCopyText: noop,
      onCopyTotpCode: noop,
      onDelete: noop,
      onEdit: noop,
      onExportAccount: noop,
      onFilterFamilyGroup: noop,
      onLaunchAndLogin: noop,
      onNavigateFamilyGroup: noop,
      onOpenOperationLog: noop,
      onOpenRemoteDesktop: noop,
      onRebind2FA: noop,
      onSignoutOtherDevices: noop,
      onShareGoogleOne: noop,
      onStatusChange: noop,
      onStopBrowser: noop,
    })
    const statusColumn = columns.find((column) => column.key === 'use_status') as
      | { render?: (value: unknown, record: unknown) => unknown }
      | undefined
    expect(statusColumn?.render).toBeTypeOf('function')

    const element = statusColumn!.render!(undefined, {
      id: 7,
      email: 'status@example.com',
      status: 'retired',
      _rowKind: 'account',
    }) as { type?: unknown; props?: { status?: string; loading?: boolean } }

    expect(element.type).toBe(AccountStatusSelect)
    expect(element.props?.status).toBe('retired')
    expect(element.props?.loading).toBe(false)

    expect(ACCOUNT_STATUS_OPTIONS.map((item) => item.value)).toEqual([
      '',
      'unusable',
      'retired',
      'abandoned',
    ])
    expect(getAccountStatusMeta('abandoned').label).toBe('废弃号')
  })
})
