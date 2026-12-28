import { randomBytes } from 'node:crypto'
import {
  chmodSync,
  constants as fsConstants,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import path from 'node:path'

export interface DesktopEnvironmentInput {
  backendPort: number
  databaseUrl: string
  jwtSecret: string
}

const DEFAULT_SECRET_KEY_LENGTH = 48

export function randomUrlSafeSecret(byteLength = DEFAULT_SECRET_KEY_LENGTH): string {
  return randomBytes(byteLength).toString('base64url')
}

export function ensurePrivateDirectory(directory: string): void {
  mkdirSync(directory, { recursive: true, mode: 0o700 })
  try {
    const current = statSync(directory).mode & 0o777
    if ((current & 0o077) !== 0) {
      // 仅收紧当前用户数据目录，不触碰应用 bundle。
      chmodSync(directory, current & ~0o077)
    }
  } catch {
    // chmod 失败时不掩盖后续启动错误；读写会继续暴露真实原因。
  }
}

export function readOrCreateSecret(file: string, requireExisting = false): string {
  if (existsSync(file)) {
    const value = readFileSync(file, 'utf8').trim()
    if (value.length < 32) {
      throw new Error(`本机密钥文件内容无效：${file}`)
    }
    return value
  }
  if (requireExisting) {
    throw new Error(`数据库已存在，但缺少密钥文件：${file}`)
  }
  const secret = randomUrlSafeSecret()
  writeFileSync(file, `${secret}\n`, { encoding: 'utf8', mode: 0o600, flag: 'wx' })
  return secret
}

function readExistingEnvironment(file: string): Record<string, unknown> {
  if (!existsSync(file)) {
    return {}
  }
  try {
    const value: unknown = JSON.parse(readFileSync(file, 'utf8'))
    return value !== null && typeof value === 'object' && !Array.isArray(value)
      ? value as Record<string, unknown>
      : {}
  } catch {
    return {}
  }
}

export function buildDesktopEnvironment(
  existing: Record<string, unknown>,
  input: DesktopEnvironmentInput,
): Record<string, unknown> {
  const existingSecret = typeof existing.secret_key === 'string' && existing.secret_key.length >= 32
    ? existing.secret_key
    : ''
  const result: Record<string, unknown> = {
    host: '127.0.0.1',
    port: input.backendPort,
    frontend_port: input.backendPort,
    cors_origins: [],
    token_expire_minutes: typeof existing.token_expire_minutes === 'number'
      ? existing.token_expire_minutes
      : 480,
    database_url: input.databaseUrl,
    secret_key: existingSecret || input.jwtSecret,
    oauth_client_id: typeof existing.oauth_client_id === 'string'
      ? existing.oauth_client_id
      : '',
    oauth_client_secret: typeof existing.oauth_client_secret === 'string'
      ? existing.oauth_client_secret
      : '',
  }
  for (const preserveKey of ['recovery_code'] as const) {
    if (existing[preserveKey] !== undefined) {
      result[preserveKey] = existing[preserveKey]
    }
  }
  return result
}

export function writeDesktopEnvironment(
  file: string,
  input: DesktopEnvironmentInput,
): { value: Record<string, unknown>; jwtSecret: string } {
  const existing = readExistingEnvironment(file)
  const value = buildDesktopEnvironment(existing, input)
  const jwtSecret = String(value.secret_key)
  const temporary = `${file}.tmp-${process.pid}`
  writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`, {
    encoding: 'utf8',
    mode: 0o600,
    flag: 'wx',
  })
  renameSync(temporary, file)
  return { value, jwtSecret }
}

export function makeDatabaseUrl(port: number, user: string, databasePassword: string): string {
  return `postgresql://${encodeURIComponent(user)}:${encodeURIComponent(databasePassword)}@127.0.0.1:${port}/accops`
}

export function ensureFileMode(file: string, mode: number): void {
  if (!existsSync(file)) {
    return
  }
  try {
    const current = statSync(file).mode & 0o777
    if (current !== mode) {
      chmodSync(file, mode)
    }
  } catch {
    // 权限收紧是加固步骤；后续实际访问会验证可用性。
  }
}
