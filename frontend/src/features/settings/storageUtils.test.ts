import { describe, expect, it } from 'vitest';

import type { StorageStats } from '@/api/browser';
import {
  formatBytes,
  formatCleanupSummary,
  formatCleanupTrigger,
  getReclaimableBytes,
  getReclaimablePercent,
} from './storageUtils';

describe('storageUtils', () => {
  it('formats byte sizes across units safely', () => {
    expect(formatBytes(0)).toBe('0 B');
    expect(formatBytes(-10)).toBe('0 B');
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(496 * 1024)).toBe('496 KB');
    expect(formatBytes(39.32 * 1024 * 1024)).toBe('39.3 MB');
  });

  it('computes total reclaimable bytes and percentage including orphans and expired logs', () => {
    const stats: StorageStats = {
      total_bytes: 40 * 1024 * 1024,
      profile_count: 18,
      cleanable_bytes: 1 * 1024 * 1024,
      orphan_count: 14,
      orphan_bytes: 28 * 1024 * 1024,
      logs_bytes: 2 * 1024 * 1024,
      expired_logs_bytes: 1 * 1024 * 1024,
      auto_clean_enabled: true,
      last_auto_clean: null,
      profiles: [],
    };

    expect(getReclaimableBytes(stats)).toBe(30 * 1024 * 1024);
    expect(getReclaimablePercent(stats)).toBe(75);
    expect(getReclaimablePercent(null)).toBe(0);
  });

  it('formats trigger labels and cleanup summary without Invalid Date', () => {
    expect(formatCleanupTrigger('browser_stop')).toBe('关闭浏览器自动清理');
    expect(formatCleanupTrigger('threshold')).toBe('超阈值自动清理');
    expect(formatCleanupTrigger('manual')).toBe('手动立即清理');
    expect(formatCleanupTrigger('unknown')).toBe('自动清理');

    const summary = formatCleanupSummary({
      ran_at: '2026-12-22T03:30:00+00:00',
      trigger: 'startup',
      freed_bytes: 28 * 1024 * 1024,
      cleaned_count: 4,
      removed_orphans: 14,
      cleaned_logs: 2,
      pruned_dead: 1,
    });
    expect(summary).toContain('启动自动巡检');
    expect(summary).toContain('12/22 11:30');
    expect(summary).toContain('28.0 MB');
    expect(summary).toContain('回收 14 个孤儿目录');
    expect(summary).toContain('清理 2 个过期日志');
    expect(summary).toContain('剔除 1 个僵尸记录');
    expect(summary).not.toContain('Invalid Date');
  });
});
