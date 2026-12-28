/** 远程桌面 / 本机人工验证浏览器相关 API */
import client, { API_PREFIX } from './client'
import { config } from '@/config'

export type VncSessionMode = 'docker' | 'native'

export interface VncStatus {
  available: boolean
  reason: string
  mode?: VncSessionMode
}

export interface VncSessionRequest {
  profile_id?: number | null
  account_id?: number | null
}

export interface VncSessionResponse {
  available: boolean
  mode?: VncSessionMode
  viewer_url: string
  expires_in: number
  focused: boolean
  profile_id: number | null
}

export function normalizeVncSessionMode(
  mode: VncSessionResponse['mode'],
  viewerUrl: string,
): VncSessionMode {
  if (mode === 'native' || mode === 'docker') {
    return mode
  }
  // 兼容未返回 mode 的旧后端：旧协议始终返回 noVNC viewer_url。
  return viewerUrl.trim() ? 'docker' : 'native'
}

/** 将后端返回的 viewer_url 解析为可嵌入 iframe / 新窗口打开的最终 URL */
export function resolveVncViewerUrl(
  viewerUrl: string,
  apiBaseUrl: string = config.apiBaseUrl,
): string {
  const trimmed = viewerUrl.trim()
  if (!trimmed) {
    return ''
  }
  if (/^https?:\/\//i.test(trimmed)) {
    return trimmed
  }
  const base = apiBaseUrl.trim().replace(/\/+$/, '')
  if (!base) {
    return trimmed
  }
  return trimmed.startsWith('/') ? `${base}${trimmed}` : `${base}/${trimmed}`
}

export const getVncStatus = () =>
  client.get<VncStatus>(`${API_PREFIX}/vnc/status`)

export const createVncSession = (payload: VncSessionRequest = {}) =>
  client.post<VncSessionResponse>(`${API_PREFIX}/vnc/session`, payload)
