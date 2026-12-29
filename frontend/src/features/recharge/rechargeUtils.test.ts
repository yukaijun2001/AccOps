import { describe, expect, it } from 'vitest'
import { getAccountRechargeMeta } from './rechargeUtils'

describe('getAccountRechargeMeta', () => {
  it('展示支持充值、不支持、检测失败与未检测状态', () => {
    expect(getAccountRechargeMeta({ status: 'supported' }).label).toBe('支持充值')
    expect(getAccountRechargeMeta({ status: 'unsupported' }).label).toBe('不支持')
    expect(getAccountRechargeMeta({ status: 'error' }).label).toBe('检测失败')
    expect(getAccountRechargeMeta({ status: '' }).label).toBe('未检测')
  })

  it('把最近检测说明和检测时间放到悬浮提示里', () => {
    const meta = getAccountRechargeMeta({
      status: 'supported',
      message: 'Ultra 20x limits 支持充值：已出现添加支付方式入口',
      checkedAt: '2026-12-29T08:00:00Z',
    })
    expect(meta.tooltip).toContain('已出现添加支付方式入口')
    expect(meta.tooltip).toContain('检测时间：')
  })
})
