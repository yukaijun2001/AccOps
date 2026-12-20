import { describe, expect, it } from 'vitest'

import { browserActionHint } from './runtime'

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
