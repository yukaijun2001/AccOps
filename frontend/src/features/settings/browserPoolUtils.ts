import type { ReclaimIdleResult } from '@/api/browser';
import type { Settings } from '@/api/settings';

export interface BrowserPoolSettingsValues {
  max_concurrent_browsers: number;
  browser_idle_timeout_minutes: number;
  browser_manual_wait_minutes: number;
  browser_max_rss_mb: number;
}

export const BROWSER_POOL_LIMITS = {
  // 0 表示无上限；正整数可按需限流，不再设置最大值。
  max_concurrent_browsers: { min: 0, max: null, defaultValue: 0 },
  browser_idle_timeout_minutes: { min: 0, max: 120, defaultValue: 10 },
  browser_manual_wait_minutes: { min: 5, max: 120, defaultValue: 20 },
  browser_max_rss_mb: { min: 0, max: 8192, defaultValue: 1200 },
} as const;

export function clampInt(
  value: number | null | undefined,
  min: number,
  max: number | null,
  fallback: number,
): number {
  if (value == null || !Number.isFinite(value)) {
    return fallback;
  }
  const rounded = Math.max(min, Math.round(value));
  return max == null ? rounded : Math.min(max, rounded);
}

export function normalizeBrowserPoolSettings(
  raw?: Partial<Settings> | null,
): BrowserPoolSettingsValues {
  return {
    max_concurrent_browsers: clampInt(
      raw?.max_concurrent_browsers,
      BROWSER_POOL_LIMITS.max_concurrent_browsers.min,
      BROWSER_POOL_LIMITS.max_concurrent_browsers.max,
      BROWSER_POOL_LIMITS.max_concurrent_browsers.defaultValue,
    ),
    browser_idle_timeout_minutes: clampInt(
      raw?.browser_idle_timeout_minutes,
      BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.min,
      BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.max,
      BROWSER_POOL_LIMITS.browser_idle_timeout_minutes.defaultValue,
    ),
    browser_manual_wait_minutes: clampInt(
      raw?.browser_manual_wait_minutes,
      BROWSER_POOL_LIMITS.browser_manual_wait_minutes.min,
      BROWSER_POOL_LIMITS.browser_manual_wait_minutes.max,
      BROWSER_POOL_LIMITS.browser_manual_wait_minutes.defaultValue,
    ),
    browser_max_rss_mb: clampInt(
      raw?.browser_max_rss_mb,
      BROWSER_POOL_LIMITS.browser_max_rss_mb.min,
      BROWSER_POOL_LIMITS.browser_max_rss_mb.max,
      BROWSER_POOL_LIMITS.browser_max_rss_mb.defaultValue,
    ),
  };
}

export function formatReclaimIdleMessage(result: ReclaimIdleResult): {
  type: 'success' | 'info';
  text: string;
} {
  const reclaimed = result.reclaimed_count ?? 0;
  const pruned = result.pruned_dead?.length ?? 0;
  const trimmed = result.trimmed_tabs ?? 0;

  const extras: string[] = [];
  if (pruned > 0) extras.push(`剔除 ${pruned} 个僵尸实例`);
  if (trimmed > 0) extras.push(`裁剪 ${trimmed} 个多余标签页`);
  const suffix = extras.length > 0 ? `（${extras.join('，')}）` : '';

  if (reclaimed > 0) {
    return {
      type: 'success',
      text: `已回收 ${reclaimed} 个空闲浏览器${suffix}`,
    };
  }
  if (extras.length > 0) {
    return {
      type: 'success',
      text: `未发现需关闭的空闲浏览器，已${extras.join('、')}`,
    };
  }
  return {
    type: 'info',
    text: '当前没有达到回收条件的空闲浏览器（忙碌或等待人工验证中的浏览器会被保护）',
  };
}
