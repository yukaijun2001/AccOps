import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import {
  buildDesktopEnvironment,
  ensurePrivateDirectory,
  makeDatabaseUrl,
  readOrCreateSecret,
  writeDesktopEnvironment,
} from './files.js'

test('数据库凭据 URL 会正确编码特殊字符', () => {
  const value = makeDatabaseUrl(54321, 'accops', 'a:b/@?c')
  assert.equal(value, 'postgresql://accops:a%3Ab%2F%40%3Fc@127.0.0.1:54321/accops')
})

test('密钥文件只创建一次且仅当前用户可读写', () => {
  const directory = mkdtempSync(path.join(os.tmpdir(), 'accops-secret-test-'))
  try {
    const file = path.join(directory, 'database-secret')
    const first = readOrCreateSecret(file)
    const second = readOrCreateSecret(file, true)
    assert.equal(first, second)
    assert.ok(first.length >= 32)
    assert.equal(statSync(file).mode & 0o777, 0o600)
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('桌面环境文件保留已有登录密钥并刷新同源端口', () => {
  const directory = mkdtempSync(path.join(os.tmpdir(), 'accops-env-test-'))
  try {
    ensurePrivateDirectory(directory)
    const file = path.join(directory, 'environment.json')
    const first = writeDesktopEnvironment(file, {
      backendPort: 19001,
      databaseUrl: 'postgresql://old',
      jwtSecret: 'initial-signing-secret-1234567890',
    })
    const preservedSecret = String(first.value.secret_key)

    const second = writeDesktopEnvironment(file, {
      backendPort: 19002,
      databaseUrl: 'postgresql://new',
      jwtSecret: 'different-signing-secret-123456789',
    })
    assert.equal(second.value.secret_key, preservedSecret)
    assert.equal(second.value.host, '127.0.0.1')
    assert.equal(second.value.port, 19002)
    assert.equal(second.value.frontend_port, 19002)
    assert.equal(second.value.database_url, 'postgresql://new')
    assert.equal(statSync(file).mode & 0o777, 0o600)

    const stored = JSON.parse(readFileSync(file, 'utf8')) as Record<string, unknown>
    assert.equal(stored.secret_key, preservedSecret)
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('环境文件损坏时不会泄露旧凭据或中断启动', () => {
  const value = buildDesktopEnvironment(
    { token_expire_minutes: 60, unknown_secret: 'must-not-forward' },
    {
      backendPort: 19003,
      databaseUrl: 'postgresql://new',
      jwtSecret: 'fresh-signing-secret-12345678901234',
    },
  )
  assert.equal(value.token_expire_minutes, 60)
  assert.equal(value.unknown_secret, undefined)
})

test('数据库已初始化但密钥丢失时拒绝静默重建', () => {
  const directory = mkdtempSync(path.join(os.tmpdir(), 'accops-missing-secret-'))
  try {
    const file = path.join(directory, 'database-secret')
    writeFileSync(file, 'bad', { mode: 0o600 })
    assert.throws(() => readOrCreateSecret(file, true), /密钥文件内容无效/)
    rmSync(file)
    assert.throws(() => readOrCreateSecret(file, true), /缺少密钥文件/)
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})
