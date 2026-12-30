import { spawn, type ChildProcess } from 'node:child_process'
import { createWriteStream, existsSync, mkdtempSync, rmdirSync } from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import type { Writable } from 'node:stream'

import type { DesktopRuntimeConfig } from './config.js'
import {
  ensureFileMode,
  ensurePrivateDirectory,
  makeDatabaseUrl,
  readOrCreateSecret,
  writeDesktopEnvironment,
} from './files.js'
import { findAvailableLoopbackPort } from './ports.js'
import { PostgresSidecar } from './PostgresSidecar.js'

const DATABASE_USER = 'accops'
const DATABASE_NAME = 'accops'

export interface StartFailureDetails {
  backendExitCode: number | null
  recentLogs: string[]
}

export interface RuntimeLogger {
  info: (message: string) => void
  error: (message: string, error?: unknown) => void
}

export type RuntimeComponent = 'backend' | 'postgres'

export interface RuntimeHooks {
  onUnexpectedExit?: (component: RuntimeComponent, detail: string) => void
}

const defaultLogger: RuntimeLogger = {
  info: (message) => console.log(`[desktop] ${message}`),
  error: (message, error) => console.error(`[desktop] ${message}`, error ?? ''),
}

function withTimeout<T>(promise: Promise<T>, timeoutMs: number, label: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error(`${label}超时`)), timeoutMs)
    promise.then(
      (value) => {
        clearTimeout(timer)
        resolve(value)
      },
      (error: unknown) => {
        clearTimeout(timer)
        reject(error)
      },
    )
  })
}

function requestHealth(url: string): Promise<{ statusCode: number; body: string }> {
  return new Promise((resolve, reject) => {
    const request = http.get(url, { timeout: 2500, agent: false }, (response) => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', (chunk: string) => {
        body += chunk
      })
      response.on('end', () => resolve({ statusCode: response.statusCode ?? 0, body }))
    })
    request.on('timeout', () => request.destroy(new Error('本机健康检查超时')))
    request.on('error', reject)
  })
}

async function waitForReady(url: string, timeoutMs: number, exit: () => number | null): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const exitCode = exit()
    if (exitCode !== null) {
      throw new Error(`后端进程提前退出，退出码 ${exitCode}`)
    }
    try {
      const response = await requestHealth(url)
      if (response.statusCode === 200) {
        const payload: unknown = JSON.parse(response.body)
        if (
          payload !== null
          && typeof payload === 'object'
          && (payload as { ready?: unknown }).ready === true
        ) {
          return
        }
      }
    } catch {
      // 服务启动和迁移期间连接失败属于预期状态，继续等待。
    }
    await new Promise((resolve) => setTimeout(resolve, 250))
  }
  throw new Error('后端服务未在限定时间内就绪')
}

function signalGroup(pid: number | undefined, signal: NodeJS.Signals): void {
  if (!pid) {
    return
  }
  try {
    process.kill(-pid, signal)
  } catch {
    try {
      process.kill(pid, signal)
    } catch {
      // 进程已退出。
    }
  }
}

async function waitForGroupExit(pid: number, timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    try {
      process.kill(-pid, 0)
    } catch {
      return true
    }
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  return false
}

export class DesktopRuntime {
  private readonly config: DesktopRuntimeConfig
  private readonly logger: RuntimeLogger
  private readonly hooks: RuntimeHooks
  private readonly recentLogs: string[] = []
  private backend: ChildProcess | null = null
  private backendLogStream: Writable | null = null
  private postgres: PostgresSidecar | null = null
  private backendExitCode: number | null = null
  private appUrl = ''
  private running = false
  private stopping = false
  private stopPromise: Promise<void> | null = null
  private restartPromise: Promise<string> | null = null
  private postgresSocketDir: string | null = null

  constructor(
    config: DesktopRuntimeConfig,
    logger: RuntimeLogger = defaultLogger,
    hooks: RuntimeHooks = {},
  ) {
    this.config = config
    this.logger = logger
    this.hooks = hooks
  }

  get url(): string {
    return this.appUrl
  }

  get isRunning(): boolean {
    return this.running
  }

  private rememberLog(line: string): void {
    const trimmed = line.trimEnd()
    if (!trimmed) {
      return
    }
    this.recentLogs.push(trimmed)
    if (this.recentLogs.length > 80) {
      this.recentLogs.shift()
    }
  }

  private createLogStream(name: string): Writable {
    ensurePrivateDirectory(this.config.logsDir)
    const stream = createWriteStream(path.join(this.config.logsDir, name), {
      flags: 'a',
      mode: 0o600,
    })
    ensureFileMode(path.join(this.config.logsDir, name), 0o600)
    return stream
  }

  private async startPostgres(secret: string): Promise<number> {
    const port = await findAvailableLoopbackPort()
    const databaseDir = path.join(this.config.dataDir, 'postgres')
    // PostgreSQL 的 Unix socket 路径最长只有约 103 字节。应用数据目录可能位于
    // 很长的用户名或临时路径下，因此每次启动都在系统短路径下创建私有目录。
    const socketDir = mkdtempSync('/tmp/accops-pg-')
    ensurePrivateDirectory(socketDir)
    this.postgresSocketDir = socketDir
    const postgres = new PostgresSidecar({
      binDir: this.config.postgresBinDir,
      dataDir: databaseDir,
      socketDir,
      logFile: path.join(this.config.logsDir, 'postgres.log'),
      port,
      user: DATABASE_USER,
      databasePassword: secret,
      databaseName: DATABASE_NAME,
      onLog: (message) => {
        this.rememberLog(`[postgres] ${String(message)}`)
        this.logger.info(`postgres: ${String(message).trim()}`)
      },
      onError: (error) => {
        this.rememberLog(`[postgres:error] ${String(error)}`)
        this.logger.error('PostgreSQL 输出错误', error)
      },
      onUnexpectedExit: (info) => {
        if (this.stopping) {
          return
        }
        const detail = `PostgreSQL 意外退出（code=${String(info.code)}, signal=${String(info.signal)}）`
        this.rememberLog(`[postgres:exit] ${detail}`)
        this.logger.error(detail)
        this.hooks.onUnexpectedExit?.('postgres', detail)
      },
    })
    this.postgres = postgres

    if (!existsSync(path.join(databaseDir, 'PG_VERSION'))) {
      this.logger.info(`正在初始化本机 PostgreSQL：${databaseDir}`)
    }
    await postgres.initialiseIfNeeded()
    this.logger.info(`正在启动本机 PostgreSQL：127.0.0.1:${port}`)
    await postgres.start()
    await postgres.ensureDatabase()
    return port
  }

  private startBackend(port: number, databaseUrl: string, jwtSecret: string): void {
    if (!existsSync(this.config.backend.cwd)) {
      throw new Error(`后端工作目录不存在：${this.config.backend.cwd}`)
    }
    if (
      (this.config.backend.command.includes(path.sep) || path.isAbsolute(this.config.backend.command))
      && !existsSync(this.config.backend.command)
    ) {
      throw new Error(`后端可执行文件不存在：${this.config.backend.command}`)
    }

    this.backendLogStream = this.createLogStream('backend.log')
    const env: NodeJS.ProcessEnv = {
      ...process.env,
      PYTHONUNBUFFERED: '1',
      ACCOPS_DESKTOP: '1',
      ACCOPS_DOCKER: '0',
      ACCOPS_DATA_DIR: this.config.dataDir,
      ACCOPS_FRONTEND_DIST: this.config.frontendDist,
      BACKEND_HOST: '127.0.0.1',
      BACKEND_PORT: String(port),
      FRONTEND_PORT: String(port),
      GAM_DATABASE_URL: databaseUrl,
      GAM_SECRET_KEY: jwtSecret,
      GAM_HOST: '127.0.0.1',
      GAM_PORT: String(port),
      GAM_FRONTEND_PORT: String(port),
    }
    if (existsSync(this.config.chromiumBinary)) {
      env.ACCOPS_CHROMIUM_BINARY = this.config.chromiumBinary
    }
    if (this.config.fingerprintKernel && existsSync(this.config.chromiumBinary)) {
      env.ACCOPS_CHROMIUM_FINGERPRINT = '1'
    } else {
      delete env.ACCOPS_CHROMIUM_FINGERPRINT
    }
    delete env.ELECTRON_RUN_AS_NODE
    delete env.ACCOPS_UPDATE_STATUS_PATH
    delete env.ACCOPS_UPDATE_REQUEST_PATH
    delete env.ACCOPS_UPDATE_OPERATION_PATH

    const child = spawn(this.config.backend.command, this.config.backend.args, {
      cwd: this.config.backend.cwd,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: true,
    })
    this.backend = child
    this.backendExitCode = null

    const consume = (source: NodeJS.ReadableStream, prefix: string): void => {
      source.setEncoding('utf8')
      source.on('data', (chunk: string) => {
        const line = `${prefix}${chunk}`
        this.rememberLog(line)
        this.backendLogStream?.write(line)
      })
    }
    if (child.stdout) consume(child.stdout, '')
    if (child.stderr) consume(child.stderr, '[stderr] ')
    child.on('error', (error) => {
      this.backendExitCode = -1
      this.rememberLog(`[backend:error] ${error.message}`)
      this.logger.error('后端进程发生错误', error)
    })
    child.once('exit', (code, signal) => {
      this.backendExitCode = code ?? (signal ? -1 : 0)
      this.rememberLog(`[backend:exit] code=${String(code)} signal=${String(signal)}`)
      if (!this.stopping && this.running) {
        this.logger.error(`后端进程意外退出：code=${String(code)} signal=${String(signal)}`)
        this.hooks.onUnexpectedExit?.(
          'backend',
          `FastAPI 意外退出（code=${String(code)}, signal=${String(signal)}）`,
        )
      }
    })
  }

  async start(): Promise<string> {
    if (this.running) {
      return this.appUrl
    }
    if (this.stopPromise) {
      await this.stopPromise
    }
    this.stopping = false
    ensurePrivateDirectory(this.config.dataDir)
    ensurePrivateDirectory(this.config.logsDir)

    if (!existsSync(this.config.frontendDist)) {
      throw new Error(`前端构建目录不存在：${this.config.frontendDist}`)
    }

    const databaseDir = path.join(this.config.dataDir, 'postgres')
    const databasePasswordFile = path.join(this.config.dataDir, 'database-secret')
    const jwtSecretFile = path.join(this.config.dataDir, 'jwt-secret')

    try {
      const databasePassword = readOrCreateSecret(
        databasePasswordFile,
        existsSync(path.join(databaseDir, 'PG_VERSION')),
      )
      ensureFileMode(databasePasswordFile, 0o600)
      const jwtSecret = readOrCreateSecret(jwtSecretFile)
      ensureFileMode(jwtSecretFile, 0o600)

      const databasePort = await this.startPostgres(databasePassword)
      const appPort = await findAvailableLoopbackPort(new Set([databasePort]))
      const databaseUrl = makeDatabaseUrl(databasePort, DATABASE_USER, databasePassword)
      const environmentFile = path.join(this.config.dataDir, 'environment.json')
      const environment = writeDesktopEnvironment(environmentFile, {
        backendPort: appPort,
        databaseUrl,
        jwtSecret,
      })
      ensureFileMode(environmentFile, 0o600)

      this.startBackend(appPort, databaseUrl, String(environment.jwtSecret))
      this.appUrl = `http://127.0.0.1:${appPort}`
      const healthUrl = `${this.appUrl}/api/v1/environment/status`
      await waitForReady(
        healthUrl,
        this.config.backendStartTimeoutMs,
        () => this.backendExitCode,
      )
      this.running = true
      this.logger.info(`AccOps 已就绪：${this.appUrl}`)
      return this.appUrl
    } catch (error) {
      await this.stop().catch(() => undefined)
      throw error
    }
  }

  async restart(): Promise<string> {
    if (this.restartPromise) {
      return this.restartPromise
    }
    this.restartPromise = (async () => {
      await this.stop()
      return this.start()
    })().finally(() => {
      this.restartPromise = null
    })
    return this.restartPromise
  }

  async stop(): Promise<void> {
    if (this.stopPromise) {
      return this.stopPromise
    }
    this.stopping = true
    this.running = false
    this.stopPromise = (async () => {
      const backend = this.backend
      this.backend = null
      if (backend?.pid) {
        this.logger.info('正在停止 FastAPI 与自动化浏览器进程组')
        signalGroup(backend.pid, 'SIGTERM')
        if (!(await waitForGroupExit(backend.pid, 20_000))) {
          signalGroup(backend.pid, 'SIGKILL')
          await waitForGroupExit(backend.pid, 3_000)
        }
      }
      await new Promise<void>((resolve) => {
        if (!this.backendLogStream) {
          resolve()
          return
        }
        this.backendLogStream.end(() => resolve())
      })
      this.backendLogStream = null
      this.backendExitCode = null

      const postgres = this.postgres
      this.postgres = null
      if (postgres) {
        this.logger.info('正在停止本机 PostgreSQL')
        await withTimeout(postgres.stop(), 20_000, '停止 PostgreSQL').catch((error: unknown) => {
          this.logger.error('停止 PostgreSQL 失败', error)
        })
      }
      if (this.postgresSocketDir) {
        try {
          rmdirSync(this.postgresSocketDir)
        } catch {
          // 强制终止后 socket 文件可能残留；目录位于 /tmp，交给系统清理即可。
        }
        this.postgresSocketDir = null
      }
      this.appUrl = ''
    })().finally(() => {
      this.stopping = false
      this.stopPromise = null
    })
    return this.stopPromise
  }

  failureLogs(): StartFailureDetails {
    return {
      backendExitCode: this.backendExitCode,
      recentLogs: [...this.recentLogs],
    }
  }
}

export function createRuntime(config: DesktopRuntimeConfig, logger?: RuntimeLogger): DesktopRuntime {
  return new DesktopRuntime(config, logger)
}
