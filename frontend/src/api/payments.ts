import client, { API_PREFIX } from './client'

export interface PaymentProfile {
  account_id: number
  configured: boolean
  country: string
  cardholder_name: string
  address_line1: string
  address_line2: string
  city: string
  state: string
  postal_code: string
  card_last4: string
  has_card?: boolean
  has_cvc?: boolean
  expiry_month: number | null
  expiry_year: number | null
  payments_profile_id?: string
  status?: string
  payment_method_rejected?: boolean
  provider_error_code?: string
  verified_at?: string | null
}

export interface PaymentProfileInput {
  country: 'US'
  cardholder_name: string
  card_number?: string
  address_line1: string
  address_line2: string
  city: string
  state: string
  postal_code: string
  card_cvc?: string
  expiry_month: number
  expiry_year: number
}

export interface PaymentProfileGetOptions {
  signal?: AbortSignal
}

export const getPaymentProfile = (
  accountId: number,
  options: PaymentProfileGetOptions = {},
) => client.get<PaymentProfile>(`${API_PREFIX}/payments/profiles/${accountId}`, options)

export const updatePaymentProfile = (accountId: number, data: PaymentProfileInput) =>
  client.put<PaymentProfile>(`${API_PREFIX}/payments/profiles/${accountId}`, data)
