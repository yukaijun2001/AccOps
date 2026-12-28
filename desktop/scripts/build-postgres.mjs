import { execFileSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const targetRoot = path.join(desktopDir, 'build', 'postgres')
const targetBinary = path.join(targetRoot, 'bin', 'postgres')
const markerFile = path.join(desktopDir, 'build', 'postgres.runtime.json')
const force = process.env.ACCOPS_REBUILD_POSTGRES === '1'

const require = createRequire(import.meta.url)
const embeddedEntry = require.resolve('embedded-postgres')
const embeddedRequire = createRequire(embeddedEntry)
const platformEntry = embeddedRequire.resolve('@embedded-postgres/darwin-arm64')
const packageRoot = path.resolve(path.dirname(platformEntry), '..')
const nativeRoot = path.join(packageRoot, 'native')
const embeddedPackage = JSON.parse(readFileSync(path.join(path.dirname(embeddedEntry), '..', 'package.json'), 'utf8'))
const platformPackage = JSON.parse(readFileSync(path.join(packageRoot, 'package.json'), 'utf8'))
const expected = {
  platform: 'darwin-arm64',
  architecture: 'arm64',
  embeddedPostgresVersion: embeddedPackage.version,
  postgresPackageVersion: platformPackage.version,
  postgresMajorVersion: '17.9',
}

function readPostgresVersion(binary) {
  try {
    return execFileSync(binary, ['--version'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    }).trim()
  } catch {
    return ''
  }
}

function readBinaryArchitectures(binary) {
  try {
    return execFileSync('/usr/bin/lipo', ['-archs', binary], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 10_000,
    }).trim().split(/\s+/)
  } catch {
    return []
  }
}

function symlinkTargetsExist() {
  try {
    const manifest = JSON.parse(readFileSync(path.join(targetRoot, 'pg-symlinks.json'), 'utf8'))
    return manifest.every(({ target }) => {
      if (typeof target !== 'string') return false
      const relative = target.replace(/^native\//, '')
      return existsSync(path.join(targetRoot, relative))
    })
  } catch {
    return false
  }
}

if (!force && existsSync(targetBinary)) {
  let marker = null
  try {
    marker = JSON.parse(readFileSync(markerFile, 'utf8'))
  } catch {
    marker = null
  }
  const actualVersion = readPostgresVersion(targetBinary)
  const actualArchitectures = readBinaryArchitectures(targetBinary)
  const matches = marker
    && JSON.stringify(marker) === JSON.stringify(expected)
    && actualVersion.includes(expected.postgresMajorVersion)
    && actualArchitectures.includes(expected.architecture)
    && symlinkTargetsExist()
  if (matches) {
    console.log(`PostgreSQL sidecar 已存在且版本匹配：${targetBinary} (${actualVersion})`)
    process.exit(0)
  }
  console.log(
    'PostgreSQL 缓存版本、架构或完整性校验失败，将重新构建'
      + `（当前：${actualVersion || '无法读取版本'}，架构：${actualArchitectures.join(',') || '无法读取'}）`,
  )
}

if (!existsSync(path.join(nativeRoot, 'bin', 'postgres'))) {
  throw new Error(`未找到本机 PostgreSQL 二进制：${nativeRoot}`)
}

rmSync(targetRoot, { recursive: true, force: true })
mkdirSync(targetRoot, { recursive: true })
cpSync(nativeRoot, targetRoot, {
  recursive: true,
  dereference: false,
  verbatimSymlinks: true,
})

if (!existsSync(targetBinary)) {
  throw new Error(`PostgreSQL 17 复制后缺少可执行文件：${targetBinary}`)
}
const copiedVersion = readPostgresVersion(targetBinary)
if (!copiedVersion.includes(expected.postgresMajorVersion)) {
  throw new Error(`PostgreSQL 复制后版本校验失败：期望 ${expected.postgresMajorVersion}，实际 ${copiedVersion || '无法读取版本'}`)
}
const copiedArchitectures = readBinaryArchitectures(targetBinary)
if (!copiedArchitectures.includes(expected.architecture)) {
  throw new Error(
    `PostgreSQL 复制后架构校验失败：期望 ${expected.architecture}，实际 ${copiedArchitectures.join(',') || '无法读取'}`,
  )
}
writeFileSync(markerFile, `${JSON.stringify(expected, null, 2)}\n`, 'utf8')
console.log(`PostgreSQL 17 sidecar 已就绪：${targetBinary}`)
