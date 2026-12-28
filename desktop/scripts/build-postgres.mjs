import { cpSync, existsSync, mkdirSync, rmSync } from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const targetRoot = path.join(desktopDir, 'build', 'postgres')
const targetBinary = path.join(targetRoot, 'bin', 'postgres')
const force = process.env.ACCOPS_REBUILD_POSTGRES === '1'

if (!force && existsSync(targetBinary)) {
  console.log(`PostgreSQL 17 sidecar 已存在：${targetBinary}`)
  process.exit(0)
}

const require = createRequire(import.meta.url)
const embeddedEntry = require.resolve('embedded-postgres')
const embeddedRequire = createRequire(embeddedEntry)
const platformEntry = embeddedRequire.resolve('@embedded-postgres/darwin-arm64')
const packageRoot = path.resolve(path.dirname(platformEntry), '..')
const nativeRoot = path.join(packageRoot, 'native')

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
console.log(`PostgreSQL 17 sidecar 已就绪：${targetBinary}`)
