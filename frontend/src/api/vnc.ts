/** 远程桌面 / 本机人工验证浏览器相关 API */
import client, { API_PREFIX } from './client'
import { config } from '@/config'

export type VncSessionMode = 'docker' | 'native' | 'cdp'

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
  stream_url?: string
  stream_token?: string
  session_id?: string
  protocol_version?: number
}

export function normalizeVncSessionMode(
  mode: VncSessionResponse['mode'],
  viewerUrl: string,
): VncSessionMode {
  if (mode === 'native' || mode === 'docker' || mode === 'cdp') {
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

/** 只允许站内 WebSocket 相对路径或显式 ws/wss 地址，避免误把令牌发往其他协议。 */
export function resolveVncStreamUrl(
  streamUrl: string,
  wsBaseUrl: string = config.wsBaseUrl,
): string {
  const trimmed = streamUrl.trim()
  if (!trimmed) {
    return ''
  }
  if (/^wss?:\/\//i.test(trimmed)) {
    return trimmed
  }
  if (/^[a-z][a-z0-9+.-]*:/i.test(trimmed)) {
    return ''
  }
  const base = wsBaseUrl.trim().replace(/\/+$/, '')
  if (!base) {
    return trimmed
  }
  return trimmed.startsWith('/') ? `${base}${trimmed}` : `${base}/${trimmed}`
}

export const getVncStatus = () =>
  client.get<VncStatus>(`${API_PREFIX}/vnc/status`)

export const createVncSession = (payload: VncSessionRequest = {}) =>
  client.post<VncSessionResponse>(`${API_PREFIX}/vnc/session`, payload)
