import type { PaymentProfile, PaymentProfileInput } from '@/api/payments'

// 账单字段留空时使用的项目默认值（美国）。
// 与后端 backend/services/payment_profile.py 中的 DEFAULT_PAYMENT_PROFILE 保持一致。
export const DEFAULT_PAYMENT_PROFILE = {
  country: 'US',
  cardholder_name: 'Cardholder',
  address_line1: '525 Washington Boulevard',
  address_line2: '',
  city: 'Jersey City',
  state: 'NJ',
  postal_code: '07310',
} as const

export interface PaymentsCountryFormValues {
  cardholder_name: string
  card_number?: string
  expiry_month: string
  expiry_year: string
  card_cvc?: string
  address_line1: string
  address_line2: string
  city: string
  state: string
  postal_code: string
}

export type BuildPaymentProfileResult =
  | { ok: true; data: PaymentProfileInput }
  | { ok: false; message: string }

export function emptyPaymentProfile(accountId: number): PaymentProfile {
  return {
    account_id: accountId,
    configured: false,
    country: DEFAULT_PAYMENT_PROFILE.country,
    cardholder_name: DEFAULT_PAYMENT_PROFILE.cardholder_name,
    address_line1: DEFAULT_PAYMENT_PROFILE.address_line1,
    address_line2: DEFAULT_PAYMENT_PROFILE.address_line2,
    city: DEFAULT_PAYMENT_PROFILE.city,
    state: DEFAULT_PAYMENT_PROFILE.state,
    postal_code: DEFAULT_PAYMENT_PROFILE.postal_code,
    card_last4: '',
    has_card: false,
    has_cvc: false,
    expiry_month: null,
    expiry_year: null,
    payments_profile_id: '',
    status: '',
    payment_method_rejected: false,
    provider_error_code: '',
    verified_at: null,
  }
}

export function formatExpiryMonthInput(month: number | null): string {
  if (month === null || !Number.isInteger(month) || month < 1 || month > 12) {
    return ''
  }
  return String(month).padStart(2, '0')
}

export function formatExpiryYearInput(year: number | null): string {
  if (year === null || !Number.isInteger(year) || year < 0) {
    return ''
  }
  return String(year % 100).padStart(2, '0')
}

export function parseExpiryMonth(value?: string | null): number | null {
  const trimmed = (value ?? '').trim()
  if (!/^\d{1,2}$/.test(trimmed)) return null
  const month = Number(trimmed)
  return month >= 1 && month <= 12 ? month : null
}

export function parseExpiryYear(value?: string | null): number | null {
  const trimmed = (value ?? '').trim()
  if (!/^\d{2}$/.test(trimmed)) return null
  return 2000 + Number(trimmed)
}

export function toPaymentsCountryForm(profile: PaymentProfile): PaymentsCountryFormValues {
  return {
    cardholder_name: profile.cardholder_name ?? '',
    card_number: '',
    expiry_month: formatExpiryMonthInput(profile.expiry_month),
    expiry_year: formatExpiryYearInput(profile.expiry_year),
    card_cvc: '',
    address_line1: profile.address_line1 ?? '',
    address_line2: profile.address_line2 ?? '',
    city: profile.city ?? '',
    state: profile.state ?? '',
    postal_code: profile.postal_code ?? '',
  }
}

export function isValidCardNumber(value?: string): boolean {
  const digits = (value ?? '').replace(/\D/g, '')
  if (!/^\d{13,19}$/.test(digits)) return false

  let sum = 0
  let doubleDigit = false
  for (let index = digits.length - 1; index >= 0; index--) {
    let digit = Number(digits[index])
    if (doubleDigit) {
      digit *= 2
      if (digit > 9) digit -= 9
    }
    sum += digit
    doubleDigit = !doubleDigit
  }
  return sum % 10 === 0
}

export function buildPaymentProfileInput(
  values: PaymentsCountryFormValues,
  profile: PaymentProfile,
): BuildPaymentProfileResult {
  // 持卡人姓名与账单地址均为选填：留空时使用项目默认值。
  const cardholderName = values.cardholder_name.trim() || DEFAULT_PAYMENT_PROFILE.cardholder_name
  const addressLine1 = values.address_line1.trim() || DEFAULT_PAYMENT_PROFILE.address_line1
  const addressLine2 = values.address_line2.trim()
  const city = values.city.trim() || DEFAULT_PAYMENT_PROFILE.city
  const state = values.state.trim().toUpperCase() || DEFAULT_PAYMENT_PROFILE.state
  const postalCode = values.postal_code.trim() || DEFAULT_PAYMENT_PROFILE.postal_code

  if (!/^[A-Z]{2}$/.test(state)) return invalid('请输入两位美国州代码')
  if (!/^\d{5}(?:-\d{4})?$/.test(postalCode)) return invalid('请输入有效的美国邮编')
  const expiryMonth = parseExpiryMonth(values.expiry_month)
  if (expiryMonth === null) {
    return invalid('请输入有效的有效期月份（01-12）')
  }
  const expiryYear = parseExpiryYear(values.expiry_year)
  if (expiryYear === null) {
    return invalid('请输入两位有效期年份，例如 29')
  }

  const cardNumber = (values.card_number ?? '').replace(/\D/g, '')
  const cvc = (values.card_cvc ?? '').replace(/\s/g, '')
  if (!cardNumber && !profile.configured) return invalid('请输入银行卡号')
  if (cardNumber && !isValidCardNumber(cardNumber)) return invalid('银行卡号格式不正确')
  if (!cvc && !profile.configured) return invalid('请输入银行卡安全码')
  if (cvc && !/^\d{3,4}$/.test(cvc)) return invalid('银行卡安全码应为 3 或 4 位数字')

  return {
    ok: true,
    data: {
      country: DEFAULT_PAYMENT_PROFILE.country,
      cardholder_name: cardholderName,
      ...(cardNumber ? { card_number: cardNumber } : {}),
      expiry_month: expiryMonth,
      expiry_year: expiryYear,
      ...(cvc ? { card_cvc: cvc } : {}),
      address_line1: addressLine1,
      address_line2: addressLine2,
      city,
      state,
      postal_code: postalCode,
    },
  }
}

function invalid(message: string): BuildPaymentProfileResult {
  return { ok: false, message }
}
