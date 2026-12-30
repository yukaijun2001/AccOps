import { existsSync, readFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export interface BackendCommand {
  command: string
  args: string[]
  cwd: string
}

export interface DesktopRuntimeConfig {
  dataDir: string
  logsDir: string
  frontendDist: string
  backend: BackendCommand
  chromiumBinary: string
  fingerprintKernel: boolean
  postgresBinDir: string
  backendStartTimeoutMs: number
}

export interface DesktopPathOptions {
  packaged: boolean
  resourcesPath?: string
  appPath?: string
  dataDir?: string
  env?: NodeJS.ProcessEnv
}

function firstExisting(candidates: string[]): string {
  return candidates.find((candidate) => candidate && existsSync(candidate)) ?? candidates[0] ?? ''
}

function packagedBinary(resourcesPath: string, name: string): string {
  return path.join(
    resourcesPath,
    'backend',
    'accops-backend',
    'accops-backend',
    name,
  )
}

function resolvePackagedBackend(resourcesPath: string): BackendCommand {
  const executable = packagedBinary(resourcesPath, '')
  return {
    command: executable,
    args: [],
    cwd: path.dirname(executable),
  }
}

function resolveDevelopmentRoot(env: NodeJS.ProcessEnv): string {
  const explicit = env.ACCOPS_SOURCE_ROOT?.trim()
  if (explicit) {
    return path.resolve(explicit)
  }
  const currentFile = fileURLToPath(import.meta.url)
  return path.resolve(path.dirname(currentFile), '..', '..', '..')
}

function resolveDevelopmentBackend(root: string, env: NodeJS.ProcessEnv): BackendCommand {
  const override = env.ACCOPS_DESKTOP_DEV_BACKEND_CMD?.trim()
  if (override) {
    return {
      command: override,
      args: ['run.py'],
      cwd: path.join(root, 'backend'),
    }
  }

  const venvPython = path.join(root, 'backend', '.venv', 'bin', 'python')
  return {
    command: existsSync(venvPython) ? venvPython : 'python3',
    args: ['run.py'],
    cwd: path.join(root, 'backend'),
  }
}

function resolveDevelopmentChromium(root: string, env: NodeJS.ProcessEnv): string {
  if (env.ACCOPS_CHROMIUM_BINARY?.trim()) {
    return path.resolve(env.ACCOPS_CHROMIUM_BINARY.trim())
  }
  return firstExisting([
    path.join(root, 'desktop', 'build', 'chromium', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'),
    path.join(root, 'desktop', 'build', 'chromium', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
  ])
}

function resolvePackagedChromium(resourcesPath: string, env: NodeJS.ProcessEnv): string {
  if (env.ACCOPS_CHROMIUM_BINARY?.trim()) {
    return path.resolve(env.ACCOPS_CHROMIUM_BINARY.trim())
  }
  return firstExisting([
    path.join(resourcesPath, 'chromium', 'Chromium.app', 'Contents', 'MacOS', 'Chromium'),
    path.join(resourcesPath, 'chromium', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
    path.join(resourcesPath, 'chromium', 'chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
    path.join(resourcesPath, 'chromium', 'Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
  ])
}

function findAppBundleDir(binaryPath: string): string | null {
  let candidate = path.resolve(binaryPath)
  for (;;) {
    if (candidate.endsWith('.app')) {
      return candidate
    }
    const parent = path.dirname(candidate)
    if (parent === candidate) {
      return null
    }
    candidate = parent
  }
}

/**
 * 判断浏览器可执行文件是否来自随包分发的指纹内核（fingerprint-chromium）。
 * build-chromium.mjs 会在 Chromium.app 同目录写入 kernel.json，桌面端据此
 * 决定是否给后端注入 ACCOPS_CHROMIUM_FINGERPRINT，让启动参数带上 --fingerprint=*。
 */
export function isFingerprintKernelBinary(binaryPath: string): boolean {
  if (!binaryPath) {
    return false
  }
  const appDir = findAppBundleDir(binaryPath)
  if (!appDir) {
    return false
  }
  try {
    const metaPath = path.join(path.dirname(appDir), 'kernel.json')
    if (!existsSync(metaPath)) {
      return false
    }
    const meta = JSON.parse(readFileSync(metaPath, 'utf8')) as { engine?: unknown }
    return meta.engine === 'fingerprint-chromium'
  } catch {
    return false
  }
}

export function defaultDataDir(homeDirectory = os.homedir()): string {
  return path.join(homeDirectory, 'Library', 'Application Support', 'AccOps')
}

export function resolveDesktopRuntimeConfig(
  options: DesktopPathOptions,
): DesktopRuntimeConfig {
  const env = options.env ?? process.env
  const dataDir = path.resolve(options.dataDir?.trim() || defaultDataDir())
  const logsDir = path.join(dataDir, 'logs')

  if (options.packaged) {
    if (!options.resourcesPath) {
      throw new Error('打包模式缺少 resourcesPath')
    }
    const resourcesPath = path.resolve(options.resourcesPath)
    const chromiumBinary = resolvePackagedChromium(resourcesPath, env)
    return {
      dataDir,
      logsDir,
      frontendDist: path.join(resourcesPath, 'frontend'),
      backend: resolvePackagedBackend(resourcesPath),
      chromiumBinary,
      fingerprintKernel: isFingerprintKernelBinary(chromiumBinary),
      postgresBinDir: path.join(resourcesPath, 'postgres', 'bin'),
      backendStartTimeoutMs: 120_000,
    }
  }

  const root = resolveDevelopmentRoot(env)
  const chromiumBinary = resolveDevelopmentChromium(root, env)
  return {
    dataDir,
    logsDir,
    frontendDist: path.join(root, 'frontend', 'dist'),
    backend: resolveDevelopmentBackend(root, env),
    chromiumBinary,
    fingerprintKernel: isFingerprintKernelBinary(chromiumBinary),
    postgresBinDir: path.join(root, 'desktop', 'build', 'postgres', 'bin'),
    backendStartTimeoutMs: 120_000,
  }
}
