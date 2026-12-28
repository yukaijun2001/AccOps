import { describe, expect, it } from 'vitest'

import { normalizeVncSessionMode, resolveVncStreamUrl, resolveVncViewerUrl } from './vnc'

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

  it('识别桌面端 CDP 画面模式，不降级为本机窗口占位', () => {
    expect(normalizeVncSessionMode('cdp', '')).toBe('cdp')
  })

  it('兼容未返回 mode 的旧后端 viewer_url 响应', () => {
    expect(normalizeVncSessionMode(undefined, '/api/v1/novnc/vnc.html')).toBe('docker')
  })

  it('未返回 mode 且没有 viewer_url 时降级为本机窗口模式', () => {
    expect(normalizeVncSessionMode(undefined, '')).toBe('native')
  })
})

describe('resolveVncStreamUrl', () => {
  it('将站内路径拼接到同源 WebSocket 基址', () => {
    expect(resolveVncStreamUrl('/api/v1/ws/browser-cdp', 'ws://127.0.0.1:17893')).toBe(
      'ws://127.0.0.1:17893/api/v1/ws/browser-cdp',
    )
  })

  it('支持显式 wss 地址', () => {
    expect(resolveVncStreamUrl('wss://ops.example.com/ws/viewer', 'ws://127.0.0.1')).toBe(
      'wss://ops.example.com/ws/viewer',
    )
  })

  it('拒绝 http/javascript 等非 WebSocket 协议', () => {
    expect(resolveVncStreamUrl('http://127.0.0.1/ws', 'ws://127.0.0.1')).toBe('')
    expect(resolveVncStreamUrl('javascript:alert(1)', 'ws://127.0.0.1')).toBe('')
  })
})
