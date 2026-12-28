import axios from 'axios'
import client, { API_PREFIX } from './client'
import { config } from '@/config'

export interface EnvironmentStatus {
  docker: boolean
  desktop: boolean
  ready: boolean
  configured: boolean
  message: string
}

export interface SetupRequest {
  database_url?: string
  recovery_code?: string
}

interface EnvironmentValues {
  host: string
  port: number
  frontend_port: number
  cors_origins: string[]
  token_expire_minutes: number
  oauth_client_id: string
}

export interface Environment extends EnvironmentValues {
  docker: boolean
  desktop: boolean
  database_configured: boolean
  secret_key_configured: boolean
  oauth_client_secret_configured: boolean
  restart_required: boolean
}

export interface EnvironmentUpdate extends Partial<EnvironmentValues> {
  database_url?: string
  secret_key?: string
  oauth_client_secret?: string
}

// 使用与业务 API 相同的服务地址，但不携带旧登录凭据，也不触发 401 跳转。
const bootstrap = axios.create({ baseURL: config.apiBaseUrl })

export const getEnvironmentStatus = (signal: AbortSignal) =>
  bootstrap.get<EnvironmentStatus>(`${API_PREFIX}/environment/status`, { signal, timeout: 10000 })

export const setupEnvironment = (data: SetupRequest) =>
  bootstrap.post<EnvironmentStatus>(`${API_PREFIX}/environment/setup`, data)

const settingsUrl = `${API_PREFIX}/settings/environment`

export const getEnvironment = (signal: AbortSignal) =>
  client.get<Environment>(settingsUrl, { signal, timeout: 10000 })

export const updateEnvironment = (data: EnvironmentUpdate) =>
  client.put<Environment>(settingsUrl, data)
