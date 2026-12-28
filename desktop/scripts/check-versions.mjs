import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const version = readFileSync(path.join(root, 'VERSION'), 'utf8').trim()
const desktop = JSON.parse(readFileSync(path.join(root, 'desktop', 'package.json'), 'utf8'))
const backend = readFileSync(path.join(root, 'backend', 'pyproject.toml'), 'utf8')
const backendLock = readFileSync(path.join(root, 'backend', 'uv.lock'), 'utf8')
const backendVersion = /^version\s*=\s*["']([^"']+)["']/m.exec(backend)?.[1] ?? ''
const lockedBackendVersion = /\[\[package\]\]\s*\nname = "accops-backend"\s*\nversion = "([^"]+)"/m
  .exec(backendLock)?.[1] ?? ''

const mismatches = []
if (!/^\d+\.\d+\.\d+([-.][0-9A-Za-z.-]+)?$/.test(version)) {
  mismatches.push(`VERSION 格式无效：${version || '(空)'}`)
}
if (desktop.version !== version) {
  mismatches.push(`desktop/package.json=${desktop.version}，VERSION=${version}`)
}
if (backendVersion !== version) {
  mismatches.push(`backend/pyproject.toml=${backendVersion}，VERSION=${version}`)
}
if (lockedBackendVersion !== version) {
  mismatches.push(`backend/uv.lock=${lockedBackendVersion || '(未找到)'}，VERSION=${version}`)
}
if (mismatches.length) {
  console.error(`版本号不一致：\n- ${mismatches.join('\n- ')}`)
  process.exit(1)
}
console.log(`版本号一致：${version}`)
