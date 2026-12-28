import assert from 'node:assert/strict'
import test from 'node:test'

import { findAvailableLoopbackPort } from './ports.js'

test('动态端口不会与已分配端口重复', async () => {
  const first = await findAvailableLoopbackPort()
  const second = await findAvailableLoopbackPort(new Set([first]))
  assert.ok(first >= 1024 && first <= 65535)
  assert.ok(second >= 1024 && second <= 65535)
  assert.notEqual(first, second)
})
