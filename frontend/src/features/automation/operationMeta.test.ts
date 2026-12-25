import { describe, expect, it } from 'vitest'

import {
  PAYMENTS_CLOSE_PROFILE_OPERATION,
  PAYMENTS_COUNTRY_OPERATION,
  getVisibleAutomationOperations,
} from './operationMeta'

describe('getVisibleAutomationOperations', () => {
  it('只允许未入组账号看到建组和接受邀请', () => {
    const operations = getVisibleAutomationOperations({
      family_group_id: null,
      is_family_owner: false,
      family_member_count: 0,
    })

    expect(operations.map((operation) => operation.key)).toEqual([
      'family-create',
      'family-accept',
      'payments-country',
      'payments-close-profile',
    ])
  })

  it('允许管理员看到同步、邀请、移除、换号和共享 Google One', () => {
    const operations = getVisibleAutomationOperations({
      family_group_id: 12,
      is_family_owner: true,
      family_member_count: 3,
    })

    expect(operations.map((operation) => operation.key)).toEqual([
      'family-discover',
      'family-invite',
      'family-remove',
      'family-swap',
      'family-share-one',
      'payments-country',
      'payments-close-profile',
    ])

    const shareOp = operations.find((operation) => operation.key === 'family-share-one')
    expect(shareOp).toMatchObject({
      key: 'family-share-one',
      needBrowser: false,
      role: 'owner',
    })
  })

  it('手动建组但尚未在 Google 建组时（member_count 为 0）向主号展示建组按钮', () => {
    const operations = getVisibleAutomationOperations({
      family_group_id: 3,
      is_family_owner: true,
      family_member_count: 0,
    })

    expect(operations.map((operation) => operation.key)).toEqual([
      'family-discover',
      'family-create',
      'family-invite',
      'family-remove',
      'family-swap',
      'family-share-one',
      'payments-country',
      'payments-close-profile',
    ])
  })

  it('在成员已满时隐藏邀请操作', () => {
    const operations = getVisibleAutomationOperations({
      family_group_id: 12,
      is_family_owner: true,
      family_member_count: 6,
    })

    expect(operations.some((operation) => operation.key === 'family-invite')).toBe(false)
  })

  it('普通成员可以切换 Payments 地区', () => {
    const operations = getVisibleAutomationOperations({
      family_group_id: 12,
      is_family_owner: false,
      family_member_count: 4,
    })

    expect(operations.map((operation) => operation.key)).toEqual([
      'payments-country',
      'payments-close-profile',
    ])
  })

  it('Payments 地区操作需要浏览器并采用危险操作样式', () => {
    expect(PAYMENTS_COUNTRY_OPERATION).toMatchObject({
      key: 'payments-country',
      needBrowser: true,
      danger: true,
      role: 'any',
    })
  })

  it('关闭支付资料操作需要浏览器并采用危险操作样式', () => {
    expect(PAYMENTS_CLOSE_PROFILE_OPERATION).toMatchObject({
      key: 'payments-close-profile',
      label: '关闭支付资料',
      needBrowser: true,
      danger: true,
      role: 'any',
    })
  })
})
