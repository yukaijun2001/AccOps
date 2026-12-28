import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import path from 'node:path'

const desktopDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const remote = spawnSync('git', ['remote', 'get-url', 'origin'], {
  cwd: desktopDir,
  encoding: 'utf8',
}).stdout?.trim() ?? ''
const match = /github\.com[:/]([^/]+)\/AccOps(?:\.git)?\/?$/.exec(remote)
if (!process.env.ACCOPS_GITHUB_OWNER && match) {
  process.env.ACCOPS_GITHUB_OWNER = match[1]
}
if (!process.env.ACCOPS_GITHUB_OWNER) {
  console.error('无法从 git remote 推导 GitHub owner，请设置 ACCOPS_GITHUB_OWNER。')
  process.exit(1)
}

const result = spawnSync('pnpm', ['exec', 'electron-builder', ...process.argv.slice(2)], {
  cwd: desktopDir,
  stdio: 'inherit',
  env: process.env,
})
process.exit(result.status ?? 1)
