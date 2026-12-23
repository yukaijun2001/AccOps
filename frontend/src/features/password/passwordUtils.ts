/** 随机密码生成与校验工具（仅含大小写字母 A-Z/a-z 和数字 0-9，与后端保持一致） */

import type { PasswordBatchItem } from '@/api/automation'

export const PASSWORD_MIN_LENGTH = 8
export const PASSWORD_MAX_LENGTH = 64
export const PASSWORD_CUSTOM_MAX_LENGTH = 100
export const PASSWORD_DEFAULT_LENGTH = 16
export const PASSWORD_QUICK_LENGTHS = [8, 12, 16, 20, 24, 32] as const

const UPPERCASE_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
const LOWERCASE_CHARS = 'abcdefghijklmnopqrstuvwxyz'
const DIGIT_CHARS = '0123456789'
const ALPHANUMERIC_CHARS = UPPERCASE_CHARS + LOWERCASE_CHARS + DIGIT_CHARS
const ALPHANUMERIC_RE = /^[A-Za-z0-9]+$/

function secureRandomInt(maxExclusive: number): number {
  if (maxExclusive <= 1) return 0
  const cryptoObj = globalThis.crypto
  if (!cryptoObj?.getRandomValues) {
    return Math.floor(Math.random() * maxExclusive)
  }
  // 使用拒绝采样消除模运算偏差
  const limit = Math.floor(0x100000000 / maxExclusive) * maxExclusive
  const buf = new Uint32Array(1)
  while (true) {
    cryptoObj.getRandomValues(buf)
    if (buf[0] < limit) {
      return buf[0] % maxExclusive
    }
  }
}

function pickChar(charset: string): string {
  return charset[secureRandomInt(charset.length)]
}

export function clampPasswordLength(raw: number): number {
  if (!Number.isFinite(raw)) return PASSWORD_DEFAULT_LENGTH
  const rounded = Math.round(raw)
  return Math.min(PASSWORD_MAX_LENGTH, Math.max(PASSWORD_MIN_LENGTH, rounded))
}

/**
 * 生成指定位数的随机密码：
 * - 字符集严格限定为大写字母 (A-Z)、小写字母 (a-z) 和数字 (0-9)
 * - 保证至少包含 1 个大写字母、1 个小写字母和 1 个数字
 */
export function generateRandomPassword(
  length: number = PASSWORD_DEFAULT_LENGTH,
  exclude: string = '',
): string {
  if (!Number.isInteger(length) || length < PASSWORD_MIN_LENGTH || length > PASSWORD_MAX_LENGTH) {
    throw new Error(`密码位数须在 ${PASSWORD_MIN_LENGTH} 到 ${PASSWORD_MAX_LENGTH} 位之间`)
  }

  for (let attempt = 0; attempt < 16; attempt++) {
    const chars: string[] = [
      pickChar(UPPERCASE_CHARS),
      pickChar(LOWERCASE_CHARS),
      pickChar(DIGIT_CHARS),
    ]
    for (let i = 3; i < length; i++) {
      chars.push(pickChar(ALPHANUMERIC_CHARS))
    }
    // Fisher-Yates 洗牌
    for (let i = chars.length - 1; i > 0; i--) {
      const j = secureRandomInt(i + 1)
      const tmp = chars[i]
      chars[i] = chars[j]
      chars[j] = tmp
    }
    const candidate = chars.join('')
    if (!exclude || candidate !== exclude) {
      return candidate
    }
  }

  throw new Error('未能生成与原密码不同的随机密码')
}

export function isAlphanumericPassword(password: string): boolean {
  return Boolean(password) && ALPHANUMERIC_RE.test(password)
}

export type ValidatePasswordResult =
  | { ok: true; value: string }
  | { ok: false; message: string }

export function validateCustomPassword(
  password: string,
  currentPassword: string = '',
): ValidatePasswordResult {
  if (!password) {
    return { ok: false, message: '请输入新密码' }
  }
  if (password !== password.trim()) {
    return { ok: false, message: '新密码首尾不能包含空格' }
  }
  if (password.length < PASSWORD_MIN_LENGTH) {
    return { ok: false, message: `新密码至少需要 ${PASSWORD_MIN_LENGTH} 位字符` }
  }
  if (password.length > PASSWORD_CUSTOM_MAX_LENGTH) {
    return { ok: false, message: `新密码长度不能超过 ${PASSWORD_CUSTOM_MAX_LENGTH} 位` }
  }
  for (let i = 0; i < password.length; i++) {
    const code = password.charCodeAt(i)
    if (code < 32 || code > 126) {
      return { ok: false, message: '新密码仅支持可见 ASCII 字符' }
    }
  }
  if (currentPassword && password === currentPassword) {
    return { ok: false, message: '新密码不能与当前密码相同' }
  }
  return { ok: true, value: password }
}

/** 导出/复制成功改密记录文本（email----new_password） */
export function formatSuccessfulPasswordsTxt(items: ReadonlyArray<PasswordBatchItem>): string {
  return items
    .filter((item) => item.status === 'success' && Boolean(item.new_password))
    .map((item) => `${item.email}----${item.new_password}`)
    .join('\n')
}

function buildTimestamp(): string {
  const d = new Date()
  const pad = (n: number) => n.toString().padStart(2, '0')
  return (
    d.getFullYear().toString() +
    pad(d.getMonth() + 1) +
    pad(d.getDate()) +
    '-' +
    pad(d.getHours()) +
    pad(d.getMinutes()) +
    pad(d.getSeconds())
  )
}

/** 下载改密成功的账号新密码为 .txt */
export function downloadPasswordResultsTxt(items: ReadonlyArray<PasswordBatchItem>): number {
  const succeeded = items.filter((item) => item.status === 'success' && Boolean(item.new_password))
  if (succeeded.length === 0) return 0

  const text = formatSuccessfulPasswordsTxt(succeeded)
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const filename = `passwords-updated-${succeeded.length}-${buildTimestamp()}.txt`
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
  return succeeded.length
}

/** 格式化改密时间戳（MM/DD HH:mm），无效时间返回空串 */
export function formatPasswordChangedTime(changedAt?: string | null): string {
  if (!changedAt) return ''
  const date = new Date(changedAt)
  if (Number.isNaN(date.getTime())) return ''
  const dateStr = date.toLocaleDateString('zh-CN', { month: '2-digit', day: '2-digit' })
  const timeStr = date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  return `${dateStr} ${timeStr}`
}

/** 生成「新密码」字段悬停提示文案 */
export function buildNewPasswordTooltip(changedAt?: string | null, masked = false): string {
  const timeStr = formatPasswordChangedTime(changedAt)
  const action = masked ? '点击复制真实新密码' : '点击复制新密码'
  return timeStr ? `${action} · 修改于 ${timeStr}` : action
}
