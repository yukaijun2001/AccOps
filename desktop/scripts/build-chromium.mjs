import { execFileSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import {
  Browser,
  detectBrowserPlatform,
  install,
  resolveBuildId,
} from '@puppeteer/browsers'

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const targetRoot = path.join(desktopDir, 'build', 'chromium')
const cacheDir = path.join(desktopDir, 'build', 'chromium-cache')
const targetApp = path.join(targetRoot, 'Google Chrome for Testing.app')
const targetExecutable = path.join(
  targetApp,
  'Contents',
  'MacOS',
  'Google Chrome for Testing',
)
const lockFile = path.join(desktopDir, 'chromium.lock.json')
const force = process.env.ACCOPS_REBUILD_CHROMIUM === '1'

const platform = detectBrowserPlatform()
if (platform !== 'mac_arm') {
  throw new Error(`当前桌面构建仅支持 mac-arm64，检测到：${String(platform)}`)
}

const lock = existsSync(lockFile)
  ? JSON.parse(readFileSync(lockFile, 'utf8'))
  : null
const lockPlatform = typeof lock?.platform === 'string' ? lock.platform : ''
const pinnedBuild = (
  lockPlatform === platform && typeof lock?.buildId === 'string'
    ? lock.buildId
    : ''
)

function readBinaryArchitectures(executable) {
  try {
    return execFileSync('/usr/bin/lipo', ['-archs', executable], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    }).trim().split(/\s+/)
  } catch {
    return []
  }
}

function readChromeVersion(executable) {
  try {
    return execFileSync(executable, ['--version'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    }).trim()
  } catch {
    return ''
  }
}

if (!force && existsSync(targetExecutable) && pinnedBuild) {
  const actualVersion = readChromeVersion(targetExecutable)
  const architectures = readBinaryArchitectures(targetExecutable)
  if (actualVersion.includes(pinnedBuild) && architectures.includes('arm64')) {
    console.log(`Chrome for Testing 已存在且版本匹配：${targetExecutable} (${actualVersion})`)
    process.exit(0)
  }
  console.log(
    `Chrome 缓存版本或架构不匹配，将重新下载 ${pinnedBuild}`
      + `（当前：${actualVersion || '无法读取版本'}，架构：${architectures.join(',') || '无法读取'}）`,
  )
} else if (!force && existsSync(targetExecutable) && !pinnedBuild) {
  console.log('Chrome 缓存缺少匹配当前平台的版本锁，将重新解析并校验版本与架构')
}
const buildId = pinnedBuild || await resolveBuildId(Browser.CHROME, platform, 'stable')

console.log(`正在准备 Chrome for Testing ${buildId} (${platform})…`)
mkdirSync(cacheDir, { recursive: true })
const installed = await install({
  browser: Browser.CHROME,
  buildId,
  cacheDir,
})

const sourceApp = path.resolve(path.dirname(installed.executablePath), '..', '..')
if (!existsSync(sourceApp)) {
  throw new Error(`未找到 Chrome for Testing 应用包：${sourceApp}`)
}

rmSync(targetRoot, { recursive: true, force: true })
mkdirSync(targetRoot, { recursive: true })
cpSync(sourceApp, targetApp, {
  recursive: true,
  dereference: false,
  verbatimSymlinks: true,
})

if (!existsSync(targetExecutable)) {
  throw new Error(`Chrome for Testing 复制后缺少可执行文件：${targetExecutable}`)
}
const copiedVersion = readChromeVersion(targetExecutable)
if (!copiedVersion.includes(buildId)) {
  throw new Error(`Chrome 复制后版本校验失败：期望 ${buildId}，实际 ${copiedVersion || '无法读取版本'}`)
}
const copiedArchitectures = readBinaryArchitectures(targetExecutable)
if (!copiedArchitectures.includes('arm64')) {
  throw new Error(
    `Chrome 复制后架构校验失败：期望 arm64，实际 ${copiedArchitectures.join(',') || '无法读取'}`,
  )
}
writeFileSync(
  lockFile,
  `${JSON.stringify({ browser: 'chrome', platform, buildId }, null, 2)}\n`,
  'utf8',
)
console.log(`Chrome for Testing 已就绪：${targetExecutable}`)
