import { describe, expect, it } from 'vitest'

import { formatAutomationToastMessage } from './notification'

describe('formatAutomationToastMessage', () => {
  it('prefixes concurrent task messages with the account email', () => {
    expect(formatAutomationToastMessage('触发人机验证', 'test.account@example.com'))
      .toBe('[test.account@example.com] 触发人机验证')
  })

  it('does not add an empty prefix when account context is absent', () => {
    expect(formatAutomationToastMessage('触发人机验证', '  ')).toBe('触发人机验证')
  })
})
