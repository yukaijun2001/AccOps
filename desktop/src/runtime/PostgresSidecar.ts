import { spawn, type ChildProcess } from 'node:child_process'
import {
  createWriteStream,
  existsSync,
  readdirSync,
  renameSync,
  rmSync,
  rmdirSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs'
import path from 'node:path'
import type { Writable } from 'node:stream'

import pg from 'pg'

import { ensureFileMode, ensurePrivateDirectory } from './files.js'

export interface PostgresSidecarOptions {
  binDir: string
  dataDir: string
  socketDir: string
  logFile: string
  port: number
  user: string
  databasePassword: string
  databaseName: string
  onLog: (line: string) => void
  onError: (message: string, error?: unknown) => void
  onUnexpectedExit?: (info: { code: number | null; signal: NodeJS.Signals | null }) => void
}

interface ExitedProcess {
  code: number | null
  signal: NodeJS.Signals | null
}

function waitForExit(child: ChildProcess, timeoutMs: number): Promise<ExitedProcess | null> {
  if (child.exitCode !== null || child.signalCode !== null) {
    return Promise.resolve({ code: child.exitCode, signal: child.signalCode })
  }
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      child.off('exit', onExit)
      resolve(null)
    }, timeoutMs)
    const onExit = (code: number | null, signal: NodeJS.Signals | null): void => {
      clearTimeout(timer)
      resolve({ code, signal })
    }
    child.once('exit', onExit)
  })
}

export class PostgresSidecar {
  private readonly options: PostgresSidecarOptions
  private process: ChildProcess | null = null
  private logStream: Writable | null = null
  private stopping = false

  constructor(options: PostgresSidecarOptions) {
    this.options = options
  }

  private binary(name: 'initdb' | 'postgres'): string {
    const executable = path.join(this.options.binDir, name)
    if (!existsSync(executable)) {
      throw new Error(`本机 PostgreSQL 组件缺失：${executable}`)
    }
    return executable
  }

  private clusterIsInitialised(): boolean {
    return (
      existsSync(path.join(this.options.dataDir, 'PG_VERSION'))
      && existsSync(path.join(this.options.dataDir, 'global', 'pg_control'))
    )
  }

  private openLog(): Writable {
    ensurePrivateDirectory(path.dirname(this.options.logFile))
    const stream = createWriteStream(this.options.logFile, {
      flags: 'a',
      mode: 0o600,
    })
    ensureFileMode(this.options.logFile, 0o600)
    this.logStream = stream
    return stream
  }

  private attachOutput(source: NodeJS.ReadableStream | null, stream: Writable, prefix: string): void {
    if (!source) {
      return
    }
    source.setEncoding('utf8')
    source.on('data', (chunk: string) => {
      const text = `${prefix}${chunk}`
      stream.write(text)
      this.options.onLog(text)
    })
  }

  async initialiseIfNeeded(): Promise<void> {
    if (this.clusterIsInitialised()) {
      return
    }
    if (existsSync(this.options.dataDir) && readdirSync(this.options.dataDir).length > 0) {
      throw new Error(
        `PostgreSQL 数据目录不完整，已拒绝覆盖现有文件：${this.options.dataDir}`,
      )
    }

    ensurePrivateDirectory(path.dirname(this.options.dataDir))
    ensurePrivateDirectory(this.options.socketDir)
    // 先在同一文件系统上初始化临时目录，成功后再原子改名，避免 initdb 中途
    // 失败或断电留下一个看似完整、实际损坏的数据目录。
    const stagingDir = `${this.options.dataDir}.initializing-${process.pid}-${Date.now()}`
    ensurePrivateDirectory(stagingDir)
    let initialised = false
    const stream = this.logStream ?? this.openLog()
    const passwordFile = path.join(this.options.socketDir, `.initdb-password-${process.pid}`)
    writeFileSync(passwordFile, `${this.options.databasePassword}\n`, {
      encoding: 'utf8',
      mode: 0o600,
      flag: 'wx',
    })
    try {
      const child = spawn(
        this.binary('initdb'),
        [
          `--pgdata=${stagingDir}`,
          '--auth=scram-sha-256',
          `--username=${this.options.user}`,
          `--pwfile=${passwordFile}`,
          '--encoding=UTF8',
          '--lc-messages=C',
        ],
        {
          env: { ...process.env, LC_MESSAGES: 'C' },
          stdio: ['ignore', 'pipe', 'pipe'],
        },
      )
      this.attachOutput(child.stdout, stream, '')
      this.attachOutput(child.stderr, stream, '[stderr] ')
      const result = await new Promise<ExitedProcess>((resolve, reject) => {
        const timer = setTimeout(() => {
          child.kill('SIGKILL')
          reject(new Error('PostgreSQL 初始化超时'))
        }, 60_000)
        child.once('error', (error) => {
          clearTimeout(timer)
          reject(error)
        })
        child.once('exit', (code, signal) => {
          clearTimeout(timer)
          resolve({ code, signal })
        })
      })
      if (result.code !== 0) {
        throw new Error(
          `PostgreSQL 初始化失败（code=${String(result.code)}, signal=${String(result.signal)}）`,
        )
      }
      if (existsSync(this.options.dataDir)) {
        rmdirSync(this.options.dataDir)
      }
      renameSync(stagingDir, this.options.dataDir)
      initialised = true
    } finally {
      try {
        unlinkSync(passwordFile)
      } catch {
        // 临时凭据文件可能已被系统或失败路径清理。
      }
      if (!initialised) {
        try {
          rmSync(stagingDir, { recursive: true, force: true })
        } catch {
          // 清理临时初始化目录失败不影响原始目录；该目录仍不会被误认为已完成的数据集群。
        }
      }
    }
  }

  async start(): Promise<void> {
    if (this.process) {
      return
    }
    this.stopping = false
    ensurePrivateDirectory(this.options.dataDir)
    ensurePrivateDirectory(this.options.socketDir)
    const stream = this.logStream ?? this.openLog()
    const child = spawn(
      this.binary('postgres'),
      [
        '-D',
        this.options.dataDir,
        '-p',
        String(this.options.port),
        '-h',
        '127.0.0.1',
        '-k',
        this.options.socketDir,
      ],
      {
        env: { ...process.env, LC_MESSAGES: 'C' },
        stdio: ['ignore', 'pipe', 'pipe'],
      },
    )
    this.process = child
    this.attachOutput(child.stdout, stream, '')
    this.attachOutput(child.stderr, stream, '')
    let ready = false
    child.once('exit', (code, signal) => {
      if (ready && this.process === child && !this.stopping) {
        this.options.onUnexpectedExit?.({ code, signal })
      }
    })

    await new Promise<void>((resolve, reject) => {
      let stderr = ''
      let settled = false
      const finish = (error?: Error): void => {
        if (settled) {
          return
        }
        settled = true
        clearTimeout(timer)
        child.stderr?.off('data', onData)
        child.off('exit', onExit)
        child.off('error', onError)
        if (error) {
          reject(error)
        } else {
          resolve()
        }
      }
      const onData = (chunk: Buffer | string): void => {
        stderr += chunk.toString()
        if (stderr.includes('database system is ready to accept connections')) {
          finish()
        }
      }
      const onExit = (code: number | null, signal: NodeJS.Signals | null): void => {
        finish(
          new Error(
            `PostgreSQL 提前退出（code=${String(code)}, signal=${String(signal)}）：${stderr.trim().slice(-500)}`,
          ),
        )
      }
      const onError = (error: Error): void => finish(error)
      const timer = setTimeout(() => {
        finish(new Error('PostgreSQL 启动超时'))
      }, 30_000)
      child.stderr?.on('data', onData)
      child.once('exit', onExit)
      child.once('error', onError)
    })
    ready = true
    child.on('error', (error) => {
      if (this.process === child && !this.stopping) {
        this.options.onError('PostgreSQL 运行期间发生进程错误', error)
      }
    })
  }

  async ensureDatabase(): Promise<void> {
    const client = new pg.Client({
      host: '127.0.0.1',
      port: this.options.port,
      user: this.options.user,
      password: this.options.databasePassword,
      database: 'postgres',
      connectionTimeoutMillis: 5000,
      application_name: 'accops-desktop-bootstrap',
    })
    try {
      await client.connect()
      const result = await client.query(
        'SELECT 1 FROM pg_database WHERE datname = $1',
        [this.options.databaseName],
      )
      if (result.rowCount === 0) {
        await client.query(`CREATE DATABASE "${this.options.databaseName.replaceAll('"', '""')}"`)
      }
    } finally {
      await client.end().catch(() => undefined)
    }
  }

  async stop(): Promise<void> {
    this.stopping = true
    const child = this.process
    this.process = null
    if (child) {
      this.options.onLog('正在请求 PostgreSQL 正常关闭…')
      child.kill('SIGINT')
      const exited = await waitForExit(child, 15_000)
      if (!exited) {
        this.options.onError('PostgreSQL 未在限定时间内关闭，执行强制终止')
        child.kill('SIGKILL')
        await waitForExit(child, 3_000)
      }
    }
    await new Promise<void>((resolve) => {
      if (!this.logStream) {
        resolve()
        return
      }
      this.logStream.end(() => resolve())
    })
    this.logStream = null
  }
}
