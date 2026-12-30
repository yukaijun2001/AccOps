import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'

import { isFingerprintKernelBinary, resolveDesktopRuntimeConfig } from './config.js'

function makeTempRoot(): string {
  return mkdtempSync(path.join(os.tmpdir(), 'accops-desktop-config-'))
}

test('打包模式优先解析随包指纹内核 Chromium.app 并识别内核类型', () => {
  const resources = makeTempRoot()
  try {
    const binary = path.join(resources, 'chromium', 'Chromium.app', 'Contents', 'MacOS', 'Chromium')
    mkdirSync(path.dirname(binary), { recursive: true })
    writeFileSync(binary, '')
    writeFileSync(
      path.join(resources, 'chromium', 'kernel.json'),
      JSON.stringify({ engine: 'fingerprint-chromium', version: '148.0.7778.215' }),
    )

    const config = resolveDesktopRuntimeConfig({
      packaged: true,
      resourcesPath: resources,
      dataDir: path.join(resources, 'data'),
      env: {},
    })

    assert.equal(config.chromiumBinary, binary)
    assert.equal(config.fingerprintKernel, true)
  } finally {
    rmSync(resources, { recursive: true, force: true })
  }
})

test('仅有普通 Chrome for Testing 时不算指纹内核', () => {
  const resources = makeTempRoot()
  try {
    const binary = path.join(
      resources,
      'chromium',
      'Google Chrome for Testing.app',
      'Contents',
      'MacOS',
      'Google Chrome for Testing',
    )
    mkdirSync(path.dirname(binary), { recursive: true })
    writeFileSync(binary, '')

    const config = resolveDesktopRuntimeConfig({
      packaged: true,
      resourcesPath: resources,
      dataDir: path.join(resources, 'data'),
      env: {},
    })

    assert.equal(config.chromiumBinary, binary)
    assert.equal(config.fingerprintKernel, false)
    assert.equal(isFingerprintKernelBinary(binary), false)
  } finally {
    rmSync(resources, { recursive: true, force: true })
  }
})

test('显式 ACCOPS_CHROMIUM_BINARY 覆盖时不按路径猜内核类型', () => {
  const resources = makeTempRoot()
  try {
    const binary = path.join(resources, 'custom', 'Chromium.app', 'Contents', 'MacOS', 'Chromium')
    mkdirSync(path.dirname(binary), { recursive: true })
    writeFileSync(binary, '')
    writeFileSync(
      path.join(resources, 'custom', 'kernel.json'),
      JSON.stringify({ engine: 'fingerprint-chromium' }),
    )

    const config = resolveDesktopRuntimeConfig({
      packaged: false,
      dataDir: path.join(resources, 'data'),
      env: { ACCOPS_CHROMIUM_BINARY: binary },
    })

    assert.equal(config.chromiumBinary, binary)
    assert.equal(config.fingerprintKernel, true)
  } finally {
    rmSync(resources, { recursive: true, force: true })
  }
})
