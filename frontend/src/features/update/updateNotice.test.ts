import { describe, expect, it } from 'vitest'

import type { UpdateStatus } from '@/api/update'
import {
  formatUpdateCheckTime,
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
})
