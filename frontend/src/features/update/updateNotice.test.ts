import { describe, expect, it } from 'vitest'

import type { UpdateOperation, UpdateStatus } from '@/api/update'
import {
  formatUpdateCheckTime,
  getUpdateLockPhase,
  isUpdateOperationActive,
  isUpdateOperationFailed,
  shouldShowUpdate,
  shortRevision,
} from './updateNotice'

const updateStatus: UpdateStatus = {
  status: 'ok',
  branch: 'main',
  deployed_sha: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  latest_sha: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb',
  update_available: true,
  checked_at: '2026-12-25T08:00:00Z',
  last_attempt_at: '2026-12-25T08:00:00Z',
}

describe('update notice', () => {
  it('only shows a valid available update that has not been dismissed', () => {
    expect(shouldShowUpdate(updateStatus, '')).toBe(true)
    expect(shouldShowUpdate(updateStatus, updateStatus.latest_sha)).toBe(false)
    expect(shouldShowUpdate({ ...updateStatus, update_available: false }, '')).toBe(false)
    expect(shouldShowUpdate({ ...updateStatus, status: 'unknown' }, '')).toBe(false)
    expect(shouldShowUpdate({ ...updateStatus, latest_sha: '' }, '')).toBe(false)
  })

  it('shows the banner again when a newer commit appears', () => {
    const newer = {
      ...updateStatus,
      latest_sha: 'cccccccccccccccccccccccccccccccccccccccc',
    }
    expect(shouldShowUpdate(newer, updateStatus.latest_sha)).toBe(true)
  })

  it('formats short revisions and invalid check times safely', () => {
    expect(shortRevision(updateStatus.deployed_sha)).toBe('aaaaaaa')
    expect(shortRevision('')).toBe('')
    expect(formatUpdateCheckTime('')).toBe('')
    expect(formatUpdateCheckTime('not-a-date')).toBe('')
  })

  it('distinguishes active and failed update operations', () => {
    const operation: UpdateOperation = {
      active: true,
      status: 'queued',
      phase: 'waiting',
      request_id: 'a'.repeat(32),
      target_sha: updateStatus.latest_sha,
      deployed_sha: updateStatus.deployed_sha,
      message: '等待执行',
      updated_at: '2026-12-25T08:00:00Z',
    }
    expect(isUpdateOperationActive(operation)).toBe(true)
    expect(isUpdateOperationFailed(operation)).toBe(false)
    expect(isUpdateOperationActive({ ...operation, status: 'running' })).toBe(true)
    expect(isUpdateOperationActive({ ...operation, status: 'completed' })).toBe(false)
    expect(isUpdateOperationFailed({ ...operation, status: 'failed' })).toBe(true)
    expect(isUpdateOperationActive(null)).toBe(false)
  })

  it('locks the page for active and completed operations, and unlocks failures', () => {
    const base: UpdateOperation = {
      active: true,
      status: 'queued',
      phase: 'waiting',
      request_id: 'b'.repeat(32),
      target_sha: updateStatus.latest_sha,
      deployed_sha: updateStatus.deployed_sha,
      message: '等待执行',
      updated_at: '2026-12-25T08:00:00Z',
    }

    expect(getUpdateLockPhase(base)).toBe('queued')
    expect(getUpdateLockPhase({ ...base, status: 'running', phase: 'applying' })).toBe('running')
    expect(getUpdateLockPhase({ ...base, active: false, status: 'completed', phase: 'completed' })).toBe('completed')
    expect(getUpdateLockPhase({ ...base, active: false, status: 'failed', phase: 'failed' })).toBeNull()
    expect(getUpdateLockPhase({ ...base, active: false, status: 'idle', phase: 'idle' })).toBeNull()
    expect(getUpdateLockPhase(null)).toBeNull()
  })
})
