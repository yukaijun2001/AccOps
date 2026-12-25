import { describe, expect, it } from 'vitest'

import { createAccountOpState, type AccountOpState, type StepMsg } from '@/types/automation'
import {
  findActiveStep,
  getOperationLabel,
  summarizeAccountOpState,
  summarizeStepLine,
} from './opProgress'

function step(partial: Partial<StepMsg>): StepMsg {
  return { type: 'step', ...partial }
}

function state(partial: Partial<AccountOpState>): AccountOpState {
  return { ...createAccountOpState(null), ...partial }
}

describe('getOperationLabel', () => {
  it('把常见 op_key 翻译成中文', () => {
    expect(getOperationLabel('login')).toBe('登录')
    expect(getOperationLabel('payments-country')).toBe('改美区')
    expect(getOperationLabel('payments-close-profile')).toBe('关闭支付资料')
    expect(getOperationLabel('family-share-one')).toBe('共享 Google One')
    expect(getOperationLabel('change-password')).toBe('修改密码')
    expect(getOperationLabel('rebind-2fa')).toBe('换绑 2FA')
    expect(getOperationLabel('signout-others')).toBe('登出其他设备')
  })

  it('未知 op_key 原样返回，空值回退为「操作」', () => {
    expect(getOperationLabel('unknown-op')).toBe('unknown-op')
    expect(getOperationLabel(null)).toBe('操作')
  })
})

describe('findActiveStep', () => {
  it('优先返回最后一条 running 步骤', () => {
    const steps = [
      step({ step: 1, name: '打开登录页', status: 'ok' }),
      step({ step: 2, name: '输入密码', status: 'running' }),
    ]
    expect(findActiveStep(steps)?.name).toBe('输入密码')
  })

  it('没有 running 步骤时回退到最后一条记录', () => {
    const steps = [
      step({ step: 1, name: '打开登录页', status: 'ok' }),
      step({ step: 2, name: '已完成', status: 'ok' }),
    ]
    expect(findActiveStep(steps)?.name).toBe('已完成')
  })

  it('空步骤返回 null', () => {
    expect(findActiveStep([])).toBeNull()
  })
})

describe('summarizeStepLine', () => {
  it('拼接步骤名与说明', () => {
    expect(summarizeStepLine(step({ name: '打开登录页', message: 'accounts.google.com' }))).toBe(
      '打开登录页 · accounts.google.com',
    )
  })

  it('只有步骤名时不带分隔符', () => {
    expect(summarizeStepLine(step({ name: '打开登录页' }))).toBe('打开登录页')
  })
})

describe('summarizeAccountOpState', () => {
  it('无状态或空状态返回 null', () => {
    expect(summarizeAccountOpState(null)).toBeNull()
    expect(summarizeAccountOpState(createAccountOpState(null))).toBeNull()
  })

  it('运行中展示操作名与当前步骤', () => {
    const summary = summarizeAccountOpState(
      state({
        runningOpKey: 'login',
        lastOpKey: 'login',
        steps: [
          step({ step: 1, name: '开始 Google 登录', status: 'ok' }),
          step({ step: 2, name: '输入密码', status: 'running' }),
        ],
      }),
    )
    expect(summary).toMatchObject({
      phase: 'running',
      opKey: 'login',
      headline: '登录中',
      detail: '输入密码',
      stepCount: 2,
    })
    expect(summary?.activeStep?.name).toBe('输入密码')
  })

  it('还没有步骤时展示等待执行', () => {
    const summary = summarizeAccountOpState(state({ runningOpKey: 'login', lastOpKey: 'login' }))
    expect(summary?.phase).toBe('running')
    expect(summary?.detail).toBe('等待执行…')
  })

  it('排队中优先于运行中展示', () => {
    const summary = summarizeAccountOpState(
      state({
        runningOpKey: 'payments-country',
        lastOpKey: 'payments-country',
        queued: true,
        steps: [step({ step: 1, name: '任务排队中', status: 'running' })],
      }),
    )
    expect(summary).toMatchObject({ phase: 'queued', headline: '改美区排队中', detail: '等待空闲槽位…' })
  })

  it('取消中优先于运行中展示', () => {
    const summary = summarizeAccountOpState(
      state({
        runningOpKey: 'login',
        lastOpKey: 'login',
        queued: true,
        cancelling: true,
        steps: [step({ step: 1, name: '取消操作', status: 'running' })],
      }),
    )
    expect(summary).toMatchObject({ phase: 'cancelling', headline: '登录取消中' })
  })

  it('失败时展示操作名与结果信息', () => {
    const summary = summarizeAccountOpState(
      state({
        lastOpKey: 'login',
        resultSuccess: false,
        resultMsg: '需要人机验证',
      }),
    )
    expect(summary).toMatchObject({
      phase: 'failed',
      headline: '登录失败',
      detail: '需要人机验证',
    })
  })

  it('被取消的失败结果展示为已取消', () => {
    const summary = summarizeAccountOpState(
      state({
        lastOpKey: 'login',
        resultSuccess: false,
        resultErrorCode: 'cancelled',
        resultMsg: '用户取消',
      }),
    )
    expect(summary).toMatchObject({ phase: 'cancelled', headline: '登录已取消' })
  })

  it('成功时展示成功与结果信息', () => {
    const summary = summarizeAccountOpState(
      state({
        lastOpKey: 'login',
        resultSuccess: true,
        resultMsg: '登录成功: testuser@gmail.com',
      }),
    )
    expect(summary).toMatchObject({
      phase: 'success',
      headline: '登录成功',
      detail: '登录成功: testuser@gmail.com',
    })
  })

  it('有 opKey 但还没有结果时保持 idle', () => {
    const summary = summarizeAccountOpState(state({ lastOpKey: 'login' }))
    expect(summary?.phase).toBe('idle')
  })
})
