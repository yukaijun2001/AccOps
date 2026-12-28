import { describe, expect, it } from 'vitest'

import {
  canFocusNativeProfile,
  resolveNativeFocusProfile,
} from './remoteDesktopSession'

describe('desktop native browser focus helpers', () => {
  it('优先使用后端会话实际解析出的 profile', () => {
    expect(resolveNativeFocusProfile(42, 7)).toBe(42)
  })

  it('后端未解析 profile 时回退到目标 profile', () => {
    expect(resolveNativeFocusProfile(null, 7)).toBe(7)
  })

  it('无 profile 时不会伪造可聚焦目标', () => {
    expect(resolveNativeFocusProfile(null, null)).toBeNull()
    expect(resolveNativeFocusProfile(0, -1)).toBeNull()
  })

  it('仅正整数的 profile 可以触发聚焦', () => {
    expect(canFocusNativeProfile(42)).toBe(true)
    expect(canFocusNativeProfile(null)).toBe(false)
    expect(canFocusNativeProfile(0)).toBe(false)
    expect(canFocusNativeProfile(1.5)).toBe(false)
  })
})
