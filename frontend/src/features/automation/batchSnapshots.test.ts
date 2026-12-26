import { describe, expect, it } from 'vitest'

import { pickActiveBatchSnapshot } from './batchSnapshots'

describe('pickActiveBatchSnapshot', () => {
  it('returns null when the backend has cleared every batch', () => {
    expect(pickActiveBatchSnapshot([])).toBeNull()
    expect(pickActiveBatchSnapshot(null)).toBeNull()
  })

  it('prefers a running batch over a newer finished result', () => {
    const finished = { batch_id: 'done', status: 'completed' }
    const running = { batch_id: 'running', status: 'running' }
    expect(pickActiveBatchSnapshot([finished, running])).toBe(running)
  })

  it('falls back to the newest finished batch when nothing is running', () => {
    const latest = { batch_id: 'latest', status: 'partial' }
    expect(pickActiveBatchSnapshot([latest])).toBe(latest)
  })
})
