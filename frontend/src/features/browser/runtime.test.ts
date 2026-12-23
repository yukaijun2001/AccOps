import { describe, expect, it } from 'vitest'

import {
  areNumberRecordsEqual,
  areNumberSetsEqual,
  browserActionHint,
} from './runtime'

describe('浏览器操作提示', () => {
  it('启动前说明独立浏览器不会共享登录状态', () => {
    expect(browserActionHint(false, false)).toContain('不共享当前浏览器的 Google 登录状态')
  })

  it('仅凭进程状态不会宣称账号已登录', () => {
    expect(browserActionHint(true, false)).toBe('关闭 AccOps 浏览器')
    for (const running of [false, true]) {
      expect(browserActionHint(running, true)).toBe('正在处理浏览器请求')
    }
  })
})

describe('浏览器状态集合比对', () => {
  it('按元素相等性比较运行态集合与映射表', () => {
    expect(areNumberSetsEqual(new Set([1, 2]), new Set([2, 1]))).toBe(true)
    expect(areNumberSetsEqual(new Set([1, 2]), new Set([1]))).toBe(false)
    expect(areNumberSetsEqual(new Set([1, 2]), new Set([1, 3]))).toBe(false)

    expect(areNumberRecordsEqual({ 1: 10, 2: 20 }, { 2: 20, 1: 10 })).toBe(true)
    expect(areNumberRecordsEqual({ 1: 10 }, { 1: 11 })).toBe(false)
    expect(areNumberRecordsEqual({ 1: 10 }, { 1: 10, 2: 20 })).toBe(false)
  })
})
