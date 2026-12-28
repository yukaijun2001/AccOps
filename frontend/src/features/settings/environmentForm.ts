import type { Environment, EnvironmentUpdate } from '@/api/environment'

// 不将配置状态标记或密码占位符写回 API。
export function environmentFields(saved: Environment) {
  return {
    host: saved.host,
    port: saved.port,
    frontend_port: saved.frontend_port,
    cors_origins: saved.cors_origins.join('\n'),
    token_expire_minutes: saved.token_expire_minutes,
    oauth_client_id: saved.oauth_client_id,
    database_url: saved.docker ? 'postgres:5432/accops' : '',
    secret_key: '',
    oauth_client_secret: '',
    clear_oauth_secret: false,
  }
}

export type EnvironmentFields = ReturnType<typeof environmentFields>

export function environmentChanges(saved: Environment, values: EnvironmentFields): EnvironmentUpdate {
  const changes: EnvironmentUpdate = {}
  const host = values.host.trim()
  const clientId = values.oauth_client_id.trim()
  const origins = values.cors_origins.split(/[,，\s]+/).filter(Boolean)
  if (!saved.docker && !saved.desktop && host !== saved.host) changes.host = host
  if (!saved.docker && !saved.desktop && values.port !== saved.port) changes.port = values.port
  if (!saved.desktop && values.frontend_port !== saved.frontend_port) changes.frontend_port = values.frontend_port
  if (values.token_expire_minutes !== saved.token_expire_minutes) changes.token_expire_minutes = values.token_expire_minutes
  if (clientId !== saved.oauth_client_id) changes.oauth_client_id = clientId
  if (!saved.desktop && origins.join('\n') !== saved.cors_origins.join('\n')) changes.cors_origins = origins
  if (!saved.docker && !saved.desktop && values.database_url.trim()) changes.database_url = values.database_url.trim()
  if (!saved.desktop && values.secret_key.trim()) changes.secret_key = values.secret_key
  if (values.clear_oauth_secret) changes.oauth_client_secret = ''
  else if (values.oauth_client_secret.trim()) changes.oauth_client_secret = values.oauth_client_secret
  return changes
}
