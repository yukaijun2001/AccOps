import { describe, expect, it } from 'vitest'

import { formatDesktopVersion } from './desktopVersion'

describe('formatDesktopVersion', () => {
  it('adds a compact v prefix', () => {
    expect(formatDesktopVersion('0.6.2')).toBe('v0.6.2')
  })

  it('does not duplicate an existing v prefix', () => {
    expect(formatDesktopVersion('V0.6.2')).toBe('V0.6.2')
  })

  it('shows a loading label before the desktop state arrives', () => {
    expect(formatDesktopVersion(undefined)).toBe('读取中')
    expect(formatDesktopVersion('  ')).toBe('读取中')
  })
})
