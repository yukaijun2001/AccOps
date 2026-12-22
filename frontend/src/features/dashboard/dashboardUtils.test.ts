import { describe, expect, it } from 'vitest';

import {
  DEFAULT_DASHBOARD_AUTO_REFRESH,
  buildAccountSearchRoute,
  formatClockTime,
  formatDashboardTime,
  formatDurationMs,
  getAccountStatusMeta,
  getAutomationActionMeta,
  getJobStatusMeta,
  getPaymentBadgeMeta,
  getSeatUsageMeta,
  getSubscriptionMeta,
  parseDashboardDate,
} from './dashboardUtils';

describe('dashboardUtils - time parsing & formatting', () => {
  it('enables dashboard auto-refresh by default', () => {
    expect(DEFAULT_DASHBOARD_AUTO_REFRESH).toBe(true);
  });

  it('parses ISO strings with +00:00 or Z offset without Invalid Date', () => {
    const fromOffset = formatDashboardTime('2026-12-22T03:15:00+00:00');
    const fromZulu = formatDashboardTime('2026-12-22T03:15:00Z');
    const fromBare = formatDashboardTime('2026-12-22T03:15:00');
    const fromSpace = formatDashboardTime('2026-12-22 03:15:00');

    expect(fromOffset).toBe('12/22 11:15');
    expect(fromZulu).toBe('12/22 11:15');
    expect(fromBare).toBe('12/22 11:15');
    expect(fromSpace).toBe('12/22 11:15');
  });

  it('preserves non-UTC timezone offsets accurately', () => {
    // 2026-12-22 19:30:00+08:00 === 12/22 19:30 Asia/Shanghai
    expect(formatDashboardTime('2026-12-22T19:30:00+08:00')).toBe('12/22 19:30');
    expect(formatDashboardTime('2026-12-22T19:30:45+08:00', { includeSeconds: true })).toBe(
      '12/22 19:30:45',
    );
  });

  it('returns fallback dash on null, empty, or malformed dates', () => {
    expect(parseDashboardDate(null)).toBeNull();
    expect(parseDashboardDate('')).toBeNull();
    expect(parseDashboardDate('not-a-date')).toBeNull();
    expect(formatDashboardTime(null)).toBe('-');
    expect(formatDashboardTime('   ')).toBe('-');
    expect(formatDashboardTime('invalid-timestamp')).toBe('-');
    expect(formatClockTime(null)).toBe('-');
  });
});

describe('dashboardUtils - duration, actions, status & seats', () => {
  it('formats durations cleanly across scales', () => {
    expect(formatDurationMs(null)).toBe('-');
    expect(formatDurationMs(-5)).toBe('-');
    expect(formatDurationMs(420)).toBe('<1s');
    expect(formatDurationMs(12_400)).toBe('12s');
    expect(formatDurationMs(60_000)).toBe('1m');
    expect(formatDurationMs(135_000)).toBe('2m 15s');
    expect(formatDurationMs(3_600_000)).toBe('1h');
    expect(formatDurationMs(3_900_000)).toBe('1h 5m');
  });

  it('maps known automation actions and falls back gracefully', () => {
    expect(getAutomationActionMeta('login')).toEqual({ label: '自动登录', color: 'blue' });
    expect(getAutomationActionMeta('payments-country')).toEqual({
      label: '切换美区',
      color: 'cyan',
    });
    expect(getAutomationActionMeta('family-swap')).toEqual({
      label: '家庭组换号',
      color: 'gold',
    });
    expect(getAutomationActionMeta('custom-op')).toEqual({
      label: 'custom-op',
      color: 'default',
    });
    expect(getAutomationActionMeta('')).toEqual({ label: '后台任务', color: 'default' });
  });

  it('maps job statuses', () => {
    expect(getJobStatusMeta('running').badgeStatus).toBe('processing');
    expect(getJobStatusMeta('completed').label).toBe('已完成');
    expect(getJobStatusMeta('failed').color).toBe('error');
    expect(getJobStatusMeta('cancelled').label).toBe('已取消');
  });

  it('computes seat usage and warning tones', () => {
    expect(getSeatUsageMeta(2, 0, 6)).toEqual({
      occupied: 2,
      available: 4,
      percent: 33,
      tone: 'normal',
    });
    expect(getSeatUsageMeta(4, 1, 6)).toEqual({
      occupied: 5,
      available: 1,
      percent: 83,
      tone: 'high',
    });
    expect(getSeatUsageMeta(5, 1, 6)).toEqual({
      occupied: 6,
      available: 0,
      percent: 100,
      tone: 'full',
    });
  });

  it('derives payment, account status, subscription badges and routes', () => {
    expect(getPaymentBadgeMeta('US', 'verified')).toEqual({ label: '美区 US', color: 'success' });
    expect(getPaymentBadgeMeta('JP', 'verified')).toEqual({ label: '地区 JP', color: 'warning' });
    expect(getPaymentBadgeMeta('US', 'failed')).toEqual({ label: '改区失败', color: 'error' });
    expect(getPaymentBadgeMeta('US', 'configured')).toEqual({
      label: '待切换',
      color: 'processing',
    });
    expect(getPaymentBadgeMeta('', '')).toEqual({ label: '地区未知', color: 'default' });
    expect(getPaymentBadgeMeta('', '', 'US', 'verified')).toEqual({
      label: '美区 US',
      color: 'success',
    });
    expect(getPaymentBadgeMeta('', '', 'NONE', 'verified')).toEqual({
      label: '无付款资料',
      color: 'warning',
    });

    expect(getAccountStatusMeta('')).toBeNull();
    expect(getAccountStatusMeta('unusable')?.label).toBe('不可用');
    expect(getAccountStatusMeta('retired')?.label).toBe('已退组');

    expect(getSubscriptionMeta('ultra')).toEqual({ label: 'Ultra', color: 'purple' });
    expect(getSubscriptionMeta('free')).toEqual({ label: 'Free', color: 'default' });
    expect(getSubscriptionMeta('')).toBeNull();

    expect(buildAccountSearchRoute('user+1@example.com')).toBe(
      '/accounts?search=user%2B1%40example.com',
    );
    expect(buildAccountSearchRoute('')).toBe('/accounts');
  });
});
