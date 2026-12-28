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

if (!force && existsSync(targetExecutable)) {
  console.log(`Chrome for Testing 已存在：${targetExecutable}`)
  process.exit(0)
}

const platform = detectBrowserPlatform()
if (platform !== 'mac_arm') {
  throw new Error(`当前桌面构建仅支持 mac-arm64，检测到：${String(platform)}`)
}

let pinnedBuild = ''
if (existsSync(lockFile)) {
  const lock = JSON.parse(readFileSync(lockFile, 'utf8'))
  if (typeof lock.buildId === 'string') {
    pinnedBuild = lock.buildId
  }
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
writeFileSync(
  lockFile,
  `${JSON.stringify({ browser: 'chrome', platform, buildId }, null, 2)}\n`,
  'utf8',
)
console.log(`Chrome for Testing 已就绪：${targetExecutable}`)
