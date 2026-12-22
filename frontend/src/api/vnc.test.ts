import { describe, expect, it } from 'vitest'

import { resolveVncViewerUrl } from './vnc'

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
