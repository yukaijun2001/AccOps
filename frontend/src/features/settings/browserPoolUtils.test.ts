import { describe, expect, it } from 'vitest';

import {
  BROWSER_POOL_LIMITS,
  clampInt,
  formatReclaimIdleMessage,
  normalizeBrowserPoolSettings,
} from './browserPoolUtils';

describe('browserPoolUtils', () => {
  it('clamps integer settings within backend boundaries and applies defaults', () => {
    expect(clampInt(undefined, 1, 10, 3)).toBe(3);
    expect(clampInt(0, 1, 10, 3)).toBe(1);
    expect(clampInt(99, 1, 10, 3)).toBe(10);
    expect(clampInt(4.6, 1, 10, 3)).toBe(5);
    expect(clampInt(99, 0, null, 0)).toBe(99);
    expect(clampInt(-3, 0, null, 0)).toBe(0);

    expect(normalizeBrowserPoolSettings(null)).toEqual({
      max_concurrent_browsers: BROWSER_POOL_LIMITS.max_concurrent_browsers.defaultValue,
      browser_idle_timeout_minutes: BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.defaultValue,
      browser_manual_wait_minutes: BROWSER_POOL_LIMITS.browser_manual_wait_minutes.defaultValue,
      browser_max_rss_mb: BROWSER_POOL_LIMITS.browser_max_rss_mb.defaultValue,
    });

    expect(
      normalizeBrowserPoolSettings({
        max_concurrent_browsers: 20,
        browser_idle_timeout_minutes: -5,
        browser_manual_wait_minutes: 2,
        browser_max_rss_mb: 99999,
      }),
    ).toEqual({
      max_concurrent_browsers: 20,
      browser_idle_timeout_minutes: 0,
      browser_manual_wait_minutes: 5,
      browser_max_rss_mb: 8192,
    });

    expect(
      normalizeBrowserPoolSettings({ max_concurrent_browsers: 0 })
        .max_concurrent_browsers,
    ).toBe(0);
  });

  it('formats reclaim idle browser feedback messages accurately', () => {
    expect(
      formatReclaimIdleMessage({
        reclaimed_profile_ids: [1, 2],
        reclaimed_count: 2,
        reasons: { '1': 'pressure_idle', '2': 'rss_limit' },
        pruned_dead: [3],
        trimmed_tabs: 4,
      }),
    ).toEqual({
      type: 'success',
      text: '已回收 2 个空闲浏览器（剔除 1 个僵尸实例，裁剪 4 个多余标签页）',
    });

    expect(
      formatReclaimIdleMessage({
        reclaimed_profile_ids: [],
        reclaimed_count: 0,
        reasons: {},
        pruned_dead: [],
        trimmed_tabs: 3,
      }),
    ).toEqual({
      type: 'success',
      text: '未发现需关闭的空闲浏览器，已裁剪 3 个多余标签页',
    });

    expect(
      formatReclaimIdleMessage({
        reclaimed_profile_ids: [],
        reclaimed_count: 0,
        reasons: {},
        pruned_dead: [],
        trimmed_tabs: 0,
      }),
    ).toEqual({
      type: 'info',
      text: '当前没有达到回收条件的空闲浏览器（忙碌或等待人工验证中的浏览器会被保护）',
    });
  });
});
