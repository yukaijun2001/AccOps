import { existsSync } from 'node:fs'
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
    path.join(resourcesPath, 'chromium', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
    path.join(resourcesPath, 'chromium', 'chrome-mac-arm64', 'Google Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
    path.join(resourcesPath, 'chromium', 'Chrome for Testing.app', 'Contents', 'MacOS', 'Google Chrome for Testing'),
  ])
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
    return {
      dataDir,
      logsDir,
      frontendDist: path.join(resourcesPath, 'frontend'),
      backend: resolvePackagedBackend(resourcesPath),
      chromiumBinary: resolvePackagedChromium(resourcesPath, env),
      postgresBinDir: path.join(resourcesPath, 'postgres', 'bin'),
      backendStartTimeoutMs: 120_000,
    }
  }

  const root = resolveDevelopmentRoot(env)
  return {
    dataDir,
    logsDir,
    frontendDist: path.join(root, 'frontend', 'dist'),
    backend: resolveDevelopmentBackend(root, env),
    chromiumBinary: resolveDevelopmentChromium(root, env),
    postgresBinDir: path.join(root, 'desktop', 'build', 'postgres', 'bin'),
    backendStartTimeoutMs: 120_000,
  }
}
