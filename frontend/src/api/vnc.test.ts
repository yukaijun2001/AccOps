import { describe, expect, it } from 'vitest'

import { normalizeVncSessionMode, resolveVncViewerUrl } from './vnc'

describe('resolveVncViewerUrl', () => {
  it('returns same-origin relative path unchanged when apiBaseUrl is empty', () => {
    const url = '/api/v1/novnc/vnc.html#autoconnect=1&path=api%2Fv1%2Fws%2Fvnc%3Ftoken%3Dabc'
    expect(resolveVncViewerUrl(url, '')).toBe(url)
  })

  it('prefixes custom apiBaseUrl without double slashes', () => {
    const url = '/api/v1/novnc/vnc.html#autoconnect=1'
    expect(resolveVncViewerUrl(url, 'https://ops.example.com/')).toBe(
      'https://ops.example.com/api/v1/novnc/vnc.html#autoconnect=1',
    )
  })

  it('keeps absolute viewer URL untouched', () => {
    const url = 'https://vnc.example.com/vnc.html#autoconnect=1'
    expect(resolveVncViewerUrl(url, 'https://ops.example.com')).toBe(url)
  })

  it('returns empty string for blank input', () => {
    expect(resolveVncViewerUrl('   ', 'https://ops.example.com')).toBe('')
  })
})

describe('normalizeVncSessionMode', () => {
  it('保留桌面端显式 native 模式且不依赖 viewer_url', () => {
    expect(normalizeVncSessionMode('native', '')).toBe('native')
  })

  it('保留 Docker 端显式 docker 模式', () => {
    expect(normalizeVncSessionMode('docker', '/api/v1/novnc/vnc.html')).toBe('docker')
  })

  it('兼容未返回 mode 的旧后端 viewer_url 响应', () => {
    expect(normalizeVncSessionMode(undefined, '/api/v1/novnc/vnc.html')).toBe('docker')
  })

  it('未返回 mode 且没有 viewer_url 时降级为本机窗口模式', () => {
    expect(normalizeVncSessionMode(undefined, '')).toBe('native')
  })
})
