import { describe, expect, it } from 'vitest'

import type { PaymentProfile } from '@/api/payments'
import {
  buildPaymentProfileInput,
  DEFAULT_PAYMENT_PROFILE,
  toPaymentsCountryForm,
  type PaymentsCountryFormValues,
} from './paymentProfileForm'

const savedProfile: PaymentProfile = {
  account_id: 7,
  configured: true,
  country: 'US',
  cardholder_name: 'Test User',
  card_last4: '4242',
  expiry_month: 11,
  expiry_year: 2029,
  address_line1: '525 Washington Boulevard',
  address_line2: '',
  city: 'Jersey City',
  state: 'NJ',
  postal_code: '07310',
}

describe('paymentProfileForm', () => {
  it('maps a saved profile to a form without exposing card secrets', () => {
    expect(toPaymentsCountryForm(savedProfile)).toEqual({
      cardholder_name: 'Test User',
      card_number: '',
      expiry_month: '11',
      expiry_year: '29',
      card_cvc: '',
      address_line1: '525 Washington Boulevard',
      address_line2: '',
      city: 'Jersey City',
      state: 'NJ',
      postal_code: '07310',
    })
  })

  it('omits blank card secrets when retaining a saved card', () => {
    const values: PaymentsCountryFormValues = {
      cardholder_name: '  Test User  ',
      card_number: '',
      expiry_month: '12',
      expiry_year: '30',
      card_cvc: '',
      address_line1: ' 10 Main Street ',
      address_line2: ' Suite 5 ',
      city: ' Austin ',
      state: 'tx',
      postal_code: '78701',
    }

    const result = buildPaymentProfileInput(values, savedProfile)

    expect(result).toEqual({
      ok: true,
      data: {
        country: 'US',
        cardholder_name: 'Test User',
        expiry_month: 12,
        expiry_year: 2030,
        address_line1: '10 Main Street',
        address_line2: 'Suite 5',
        city: 'Austin',
        state: 'TX',
        postal_code: '78701',
      },
    })
  })

  it('requires card secrets for a new configuration', () => {
    const result = buildPaymentProfileInput({
      cardholder_name: 'Test User',
      card_number: '',
      expiry_month: '12',
      expiry_year: '30',
      card_cvc: '',
      address_line1: '10 Main Street',
      address_line2: '',
      city: 'Austin',
      state: 'TX',
      postal_code: '78701',
    }, { ...savedProfile, configured: false, card_last4: '' })

    expect(result).toEqual({ ok: false, message: '请输入银行卡号' })
  })

  it('normalizes card input and validates card secrets', () => {
    const values: PaymentsCountryFormValues = {
      cardholder_name: 'Test User',
      card_number: '4242 4242 4242 4242',
      expiry_month: '09',
      expiry_year: '29',
      card_cvc: ' 123 ',
      address_line1: '10 Main Street',
      address_line2: '',
      city: 'Austin',
      state: 'TX',
      postal_code: '78701',
    }

    const result = buildPaymentProfileInput(values, {
      ...savedProfile,
      configured: false,
      card_last4: '',
    })

    expect(result.ok).toBe(true)
    if (result.ok) {
      expect(result.data.card_number).toBe('4242424242424242')
      expect(result.data.card_cvc).toBe('123')
    }

    expect(buildPaymentProfileInput({ ...values, card_cvc: '12' }, savedProfile)).toEqual({
      ok: false,
      message: '银行卡安全码应为 3 或 4 位数字',
    })
  })

  it('rejects a card number that fails the Luhn check', () => {
    const result = buildPaymentProfileInput({
      cardholder_name: 'Test User',
      card_number: '4242 4242 4242 4241',
      expiry_month: '9',
      expiry_year: '29',
      card_cvc: '123',
      address_line1: '10 Main Street',
      address_line2: '',
      city: 'Austin',
      state: 'TX',
      postal_code: '78701',
    }, { ...savedProfile, configured: false, card_last4: '' })

    expect(result).toEqual({ ok: false, message: '银行卡号格式不正确' })
  })

  it('fills project defaults for blank optional billing fields', () => {
    const result = buildPaymentProfileInput({
      cardholder_name: '   ',
      card_number: '4242 4242 4242 4242',
      expiry_month: '9',
      expiry_year: '29',
      card_cvc: '123',
      address_line1: '',
      address_line2: '',
      city: '  ',
      state: '',
      postal_code: '',
    }, { ...savedProfile, configured: false, card_last4: '' })

    expect(result).toEqual({
      ok: true,
      data: {
        country: 'US',
        cardholder_name: DEFAULT_PAYMENT_PROFILE.cardholder_name,
        card_number: '4242424242424242',
        expiry_month: 9,
        expiry_year: 2029,
        card_cvc: '123',
        address_line1: DEFAULT_PAYMENT_PROFILE.address_line1,
        address_line2: '',
        city: DEFAULT_PAYMENT_PROFILE.city,
        state: DEFAULT_PAYMENT_PROFILE.state,
        postal_code: DEFAULT_PAYMENT_PROFILE.postal_code,
      },
    })
  })

  it('still validates non-empty state and postal code', () => {
    const base: PaymentsCountryFormValues = {
      cardholder_name: '',
      card_number: '4242424242424242',
      expiry_month: '09',
      expiry_year: '29',
      card_cvc: '123',
      address_line1: '',
      address_line2: '',
      city: '',
      state: '',
      postal_code: '',
    }

    expect(buildPaymentProfileInput({ ...base, state: 'California' }, savedProfile)).toEqual({
      ok: false,
      message: '请输入两位美国州代码',
    })
    expect(buildPaymentProfileInput({ ...base, postal_code: '1234' }, savedProfile)).toEqual({
      ok: false,
      message: '请输入有效的美国邮编',
    })
    expect(buildPaymentProfileInput({ ...base, expiry_month: '13' }, savedProfile)).toEqual({
      ok: false,
      message: '请输入有效的有效期月份（01-12）',
    })
    expect(buildPaymentProfileInput({ ...base, expiry_year: '2029' }, savedProfile)).toEqual({
      ok: false,
      message: '请输入两位有效期年份，例如 29',
    })
  })
})
