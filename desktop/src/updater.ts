import { existsSync, readFileSync } from 'node:fs'
import path from 'node:path'

import electronUpdater from 'electron-updater'

export type DesktopUpdateStatus =
  | 'disabled'
  | 'idle'
  | 'checking'
  | 'not-available'
  | 'available'
  | 'downloading'
  | 'downloaded'
  | 'error'

export interface DesktopUpdateState {
  status: DesktopUpdateStatus
  currentVersion: string
  availableVersion: string
  percent: number
  message: string
  canInstall: boolean
  isPackaged: boolean
  releaseUrl: string
}

export interface DesktopUpdaterOptions {
  currentVersion: string
  isPackaged: boolean
  resourcesPath: string
  enabled: boolean
  onBeforeInstall: () => Promise<void>
  onStateChange?: (state: DesktopUpdateState) => void
}

function readReleaseUrl(resourcesPath: string): string {
  const configured = process.env.ACCOPS_RELEASE_URL?.trim()
  if (configured) {
    return configured
  }
  const updateConfig = path.join(resourcesPath, 'app-update.yml')
  if (!existsSync(updateConfig)) {
    return ''
  }
  try {
    const text = readFileSync(updateConfig, 'utf8')
    const owner = /^owner:\s*["']?([^\s"']+)/m.exec(text)?.[1] ?? ''
    const repo = /^repo:\s*["']?([^\s"']+)/m.exec(text)?.[1] ?? 'AccOps'
    if (!owner) {
      return ''
    }
    return `https://github.com/${owner}/${repo}/releases/latest`
  } catch {
    return ''
  }
}

function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message.trim()) {
    return error.message.trim().slice(0, 500)
  }
  return String(error).slice(0, 500)
}

function escapedForRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function isMissingCurrentVersionManifest(error: unknown, currentVersion: string): boolean {
  const message = errorMessage(error)
  const missingManifest = (
    /Cannot find latest-mac\.yml/i.test(message)
    || (/latest-mac\.yml/i.test(message) && /\b404\b/.test(message))
  )
  return missingManifest && new RegExp(
    `/releases/download/v?${escapedForRegExp(currentVersion)}/latest-mac\\.yml`,
  ).test(message)
}

function readableUpdateError(error: unknown): string {
  const message = errorMessage(error)
  if (
    /Cannot find latest-mac\.yml/i.test(message)
    || (/latest-mac\.yml/i.test(message) && /\b404\b/.test(message))
  ) {
    return 'GitHub Release 尚未提供桌面更新清单（latest-mac.yml），请使用“手动下载”获取安装包。'
  }
  return message
}

/**
 * 桌面更新控制器。更新源由 electron-builder 写入 app-update.yml，
 * 渲染进程只能通过经过校验的 IPC 调用，不直接接触 Electron 对象。
 */
export class DesktopUpdater {
  private readonly options: DesktopUpdaterOptions
  private readonly updater!: typeof electronUpdater.autoUpdater
  private state: DesktopUpdateState
  private checking = false
  private downloading = false
  private installing = false
  private timer: NodeJS.Timeout | null = null
  private installWatchdog: NodeJS.Timeout | null = null

  constructor(options: DesktopUpdaterOptions) {
    this.options = options
    this.state = {
      status: options.enabled ? 'idle' : 'disabled',
      currentVersion: options.currentVersion,
      availableVersion: '',
      percent: 0,
      message: options.enabled ? '' : '当前为开发模式或本地构建，桌面自动更新未启用。',
      canInstall: false,
      isPackaged: options.isPackaged,
      releaseUrl: readReleaseUrl(options.resourcesPath),
    }
    if (!options.enabled) {
      return
    }

    this.updater = electronUpdater.autoUpdater
    this.updater.autoDownload = false
    this.updater.autoInstallOnAppQuit = false
    this.updater.allowDowngrade = false
    this.updater.allowPrerelease = false
    this.updater.on('checking-for-update', () => {
      this.updateState({
        status: 'checking',
        message: '正在检查更新…',
        canInstall: false,
      })
    })
    this.updater.on('update-available', (info: { version?: string }) => {
      this.updateState({
        status: 'available',
        availableVersion: info.version ?? '',
        message: '发现新版本，可以下载更新。',
        canInstall: false,
      })
    })
    this.updater.on('update-not-available', () => {
      this.updateState({
        status: 'not-available',
        availableVersion: '',
        message: '当前已经是最新版本。',
        canInstall: false,
      })
    })
    this.updater.on('download-progress', (progress: { percent?: number }) => {
      this.updateState({
        status: 'downloading',
        percent: Math.max(0, Math.min(100, Math.round(progress.percent ?? 0))),
        message: '正在下载更新…',
        canInstall: false,
      })
    })
    this.updater.on('update-downloaded', (info: { version?: string }) => {
      this.updateState({
        status: 'downloaded',
        availableVersion: info.version ?? this.state.availableVersion,
        percent: 100,
        message: '更新已下载，重启应用后完成安装。',
        canInstall: true,
      })
    })
    this.updater.on('error', (error: unknown) => {
      this.installing = false
      this.clearInstallWatchdog()
      if (isMissingCurrentVersionManifest(error, this.options.currentVersion)) {
        this.updateState({
          status: 'not-available',
          availableVersion: '',
          percent: 0,
          message: '当前 GitHub Release 尚未提供桌面更新清单，当前版本仍可正常使用。',
          canInstall: false,
        })
        return
      }
      this.updateState({
        status: 'error',
        message: `更新检查或下载失败：${readableUpdateError(error)}`,
        canInstall: false,
      })
    })
  }

  getState(): DesktopUpdateState {
    return { ...this.state }
  }

  private updateState(patch: Partial<DesktopUpdateState>): void {
    this.state = { ...this.state, ...patch }
    this.options.onStateChange?.({ ...this.state })
  }

  async check(): Promise<DesktopUpdateState> {
    if (
      !this.options.enabled
      || this.checking
      || this.downloading
      || this.installing
      || this.state.status === 'downloaded'
    ) {
      return this.getState()
    }
    this.checking = true
    this.updateState({
      status: 'checking',
      message: '正在检查更新…',
      canInstall: false,
    })
    try {
      await this.updater.checkForUpdates()
    } catch (error) {
      if (isMissingCurrentVersionManifest(error, this.options.currentVersion)) {
        this.updateState({
          status: 'not-available',
          availableVersion: '',
          percent: 0,
          message: '当前 GitHub Release 尚未提供桌面更新清单，当前版本仍可正常使用。',
          canInstall: false,
        })
      } else {
        this.updateState({
          status: 'error',
          message: `更新检查失败：${readableUpdateError(error)}`,
          canInstall: false,
        })
      }
    } finally {
      this.checking = false
    }
    return this.getState()
  }

  async download(): Promise<DesktopUpdateState> {
    if (!this.options.enabled || this.checking || this.downloading || this.installing) {
      return this.getState()
    }
    if (this.state.status !== 'available') {
      return this.getState()
    }
    this.downloading = true
    this.updateState({
      status: 'downloading',
      percent: 0,
      message: '正在下载更新…',
      canInstall: false,
    })
    try {
      await this.updater.downloadUpdate()
    } catch (error) {
      this.updateState({
        status: 'error',
        message: `更新下载失败：${readableUpdateError(error)}`,
        canInstall: false,
      })
    } finally {
      this.downloading = false
    }
    return this.getState()
  }

  async install(): Promise<DesktopUpdateState> {
    if (!this.options.enabled || !this.state.canInstall || this.installing) {
      return this.getState()
    }
    this.installing = true
    this.updateState({ message: '正在停止本机服务并准备重启…' })
    try {
      await this.options.onBeforeInstall()
      if (!this.installing) {
        return this.getState()
      }
      this.updater.quitAndInstall(false, true)
      // 未签名应用可能无法被 Squirrel.Mac 接管；如果进程仍在运行，给出可回退状态。
      this.installWatchdog = setTimeout(() => {
        if (!this.installing) {
          return
        }
        this.installing = false
        this.updateState({
          status: 'error',
          canInstall: false,
          message: '更新安装未能自动接管，请打开 GitHub Release 手动安装最新版本。',
        })
      }, 15_000)
      this.installWatchdog.unref?.()
    } catch (error) {
      this.installing = false
      this.updateState({
        status: 'error',
        canInstall: false,
          message: `无法安装更新：${readableUpdateError(error)}`,
      })
    }
    return this.getState()
  }

  startAutoChecks(intervalMs = 6 * 60 * 60 * 1000): void {
    if (!this.options.enabled || this.timer) {
      return
    }
    void this.check()
    this.timer = setInterval(() => {
      void this.check()
    }, intervalMs)
  }

  stop(): void {
    if (this.timer) {
      clearInterval(this.timer)
      this.timer = null
    }
    this.clearInstallWatchdog()
  }

  private clearInstallWatchdog(): void {
    if (this.installWatchdog) {
      clearTimeout(this.installWatchdog)
      this.installWatchdog = null
    }
  }
}
