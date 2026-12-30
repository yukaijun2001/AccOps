// 准备 AccOps 桌面端内置的指纹浏览器内核（fingerprint-chromium，BSD-3-Clause）。
//
// 内核来源：https://github.com/adryfish/fingerprint-chromium 的固定 macOS 版本。
// 安装包通过 electron-builder 的 extraResources 把 build/chromium 整个打进
// AccOps.app/Contents/Resources/chromium，用户不需要单独安装任何浏览器。
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  cpSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const targetRoot = path.join(desktopDir, 'build', 'chromium')
const cacheDir = path.join(desktopDir, 'build', 'chromium-cache')
const lockFile = path.join(desktopDir, 'chromium.lock.json')
const force = process.env.ACCOPS_REBUILD_CHROMIUM === '1'

const lock = existsSync(lockFile) ? JSON.parse(readFileSync(lockFile, 'utf8')) : null
const engine = typeof lock?.engine === 'string' ? lock.engine : 'fingerprint-chromium'
const repo = typeof lock?.repo === 'string' ? lock.repo : 'adryfish/fingerprint-chromium'
const tag = typeof lock?.tag === 'string' ? lock.tag : '148.0.7778.215'
const assetName =
  typeof lock?.asset === 'string'
    ? lock.asset
    : `ungoogled-chromium_${tag}-1.1_macos.dmg`
const pinnedSha256 = typeof lock?.sha256 === 'string' ? lock.sha256 : ''
const platform = typeof lock?.platform === 'string' ? lock.platform : 'mac_arm'
const version = typeof lock?.version === 'string' ? lock.version : tag

if (process.platform !== 'darwin' || process.arch !== 'arm64') {
  throw new Error(
    `当前指纹浏览器内核仅支持 mac-arm64，检测到：${process.platform}/${process.arch}`,
  )
}

const targetApp = path.join(targetRoot, 'Chromium.app')
const targetExecutable = path.join(targetApp, 'Contents', 'MacOS', 'Chromium')
const kernelMetaPath = path.join(targetRoot, 'kernel.json')

function readBinaryArchitectures(executable) {
  try {
    return execFileSync('/usr/bin/lipo', ['-archs', executable], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    })
      .trim()
      .split(/\s+/)
  } catch {
    return []
  }
}

function readBrowserVersion(executable) {
  try {
    return execFileSync(executable, ['--version'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 15_000,
    }).trim()
  } catch {
    return ''
  }
}

function readKernelMeta() {
  try {
    return JSON.parse(readFileSync(kernelMetaPath, 'utf8'))
  } catch {
    return null
  }
}

function sha256File(file) {
  return createHash('sha256').update(readFileSync(file)).digest('hex')
}

function isUpToDate() {
  if (force || !existsSync(targetExecutable)) {
    return false
  }
  const meta = readKernelMeta()
  if (!meta || meta.engine !== engine || meta.version !== version) {
    return false
  }
  const actualVersion = readBrowserVersion(targetExecutable)
  const architectures = readBinaryArchitectures(targetExecutable)
  return actualVersion.includes(tag) && architectures.includes('arm64')
}

if (isUpToDate()) {
  console.log(`指纹浏览器内核已存在且版本匹配：${targetExecutable} (${tag})`)
  process.exit(0)
}

const downloadUrl = `https://github.com/${repo}/releases/download/${tag}/${assetName}`
const dmgPath = path.join(cacheDir, assetName)
mkdirSync(cacheDir, { recursive: true })

if (!existsSync(dmgPath) || (pinnedSha256 && sha256File(dmgPath) !== pinnedSha256)) {
  const partial = `${dmgPath}.partial`
  rmSync(partial, { force: true })
  console.log(`正在下载指纹浏览器内核 ${tag}：${downloadUrl}`)
  execFileSync(
    'curl',
    ['-fL', '--retry', '3', '--retry-delay', '2', '-o', partial, downloadUrl],
    { stdio: 'inherit', timeout: 30 * 60 * 1000 },
  )
  renameSync(partial, dmgPath)
}

const actualSha = sha256File(dmgPath)
if (pinnedSha256 && actualSha !== pinnedSha256) {
  rmSync(dmgPath, { force: true })
  throw new Error(
    `内核安装包校验失败：期望 ${pinnedSha256}，实际 ${actualSha}，已删除损坏的缓存文件`,
  )
}
console.log(`内核安装包已就绪：${assetName} (${statSync(dmgPath).size} bytes, sha256=${actualSha})`)

const mountDir = mkdtempSync(path.join(os.tmpdir(), 'accops-fp-mount-'))
let mounted = false
try {
  execFileSync(
    '/usr/bin/hdiutil',
    ['attach', '-nobrowse', '-readonly', '-mountpoint', mountDir, dmgPath],
    { stdio: ['ignore', 'pipe', 'ignore'], timeout: 120_000 },
  )
  mounted = true
  const sourceApp = path.join(mountDir, 'Chromium.app')
  if (!existsSync(sourceApp)) {
    throw new Error(`挂载的内核镜像中未找到 Chromium.app：${mountDir}`)
  }
  rmSync(targetRoot, { recursive: true, force: true })
  mkdirSync(targetRoot, { recursive: true })
  cpSync(sourceApp, targetApp, {
    recursive: true,
    dereference: false,
    verbatimSymlinks: true,
  })
} finally {
  if (mounted) {
    try {
      execFileSync('/usr/bin/hdiutil', ['detach', mountDir], {
        stdio: ['ignore', 'pipe', 'ignore'],
        timeout: 120_000,
      })
    } catch {
      try {
        execFileSync('/usr/bin/hdiutil', ['detach', '-force', mountDir], {
          stdio: 'ignore',
          timeout: 120_000,
        })
      } catch {
        // 下一次构建会重新挂载，忽略卸载失败
      }
    }
  }
  rmSync(mountDir, { recursive: true, force: true })
}

if (!existsSync(targetExecutable)) {
  throw new Error(`内核复制后缺少可执行文件：${targetExecutable}`)
}
const copiedVersion = readBrowserVersion(targetExecutable)
if (!copiedVersion.includes(tag)) {
  throw new Error(`内核复制后版本校验失败：期望 ${tag}，实际 ${copiedVersion || '无法读取版本'}`)
}
const copiedArchitectures = readBinaryArchitectures(targetExecutable)
if (!copiedArchitectures.includes('arm64')) {
  throw new Error(
    `内核复制后架构校验失败：期望 arm64，实际 ${copiedArchitectures.join(',') || '无法读取'}`,
  )
}

writeFileSync(
  kernelMetaPath,
  `${JSON.stringify({ engine, version, repo, tag, asset: assetName }, null, 2)}\n`,
  'utf8',
)
writeFileSync(
  lockFile,
  `${JSON.stringify(
    {
      browser: 'fingerprint-chromium',
      engine,
      repo,
      tag,
      version,
      platform,
      asset: assetName,
      sha256: actualSha,
      appBundle: 'Chromium.app',
      executable: 'Contents/MacOS/Chromium',
    },
    null,
    2,
  )}\n`,
  'utf8',
)
console.log(`指纹浏览器内核已就绪：${targetExecutable}`)
