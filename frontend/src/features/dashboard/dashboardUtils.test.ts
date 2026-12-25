import { describe, expect, it } from 'vitest';

import {
  DEFAULT_DASHBOARD_AUTO_REFRESH,
  buildAccountSearchRoute,
  formatClockTime,
  formatDashboardTime,
  formatDurationMs,
  formatIdleDuration,
  formatMb,
  formatMemoryUsageSummary,
  getAccountStatusMeta,
  getAutomationActionMeta,
  getBrowserStateMeta,
  getJobStatusMeta,
  getMemoryPressureMeta,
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
    expect(getAutomationActionMeta('change-password')).toEqual({
      label: '修改密码',
      color: 'purple',
    });
    expect(getAutomationActionMeta('payments-country')).toEqual({
      label: '切换美区',
      color: 'cyan',
    });
    expect(getAutomationActionMeta('payments-close-profile')).toEqual({
      label: '关闭支付资料',
      color: 'volcano',
    });
    expect(getAutomationActionMeta('family-swap')).toEqual({
      label: '家庭组换号',
      color: 'gold',
    });
    expect(getAutomationActionMeta('family-share-one')).toEqual({
      label: '开启 Google One 共享',
      color: 'green',
    });
    expect(getAutomationActionMeta('custom-op')).toEqual({
      label: 'custom-op',
      color: 'default',
    });
    expect(getAutomationActionMeta('')).toEqual({ label: '后台任务', color: 'default' });
  });

  it('maps job statuses', () => {
    expect(getJobStatusMeta('queued')).toEqual({
      label: '排队中',
      color: 'gold',
      badgeStatus: 'warning',
    });
    expect(getJobStatusMeta('running').badgeStatus).toBe('processing');
    expect(getJobStatusMeta('completed').label).toBe('已完成');
    expect(getJobStatusMeta('failed').color).toBe('error');
    expect(getJobStatusMeta('cancelled').label).toBe('已取消');
  });

  it('maps memory pressure levels, browser states, MB and idle durations', () => {
    expect(getMemoryPressureMeta('normal')).toEqual({
      label: '正常',
      color: 'success',
      tone: 'normal',
    });
    expect(getMemoryPressureMeta('elevated')).toEqual({
      label: '偏高',
      color: 'gold',
      tone: 'elevated',
    });
    expect(getMemoryPressureMeta('high')).toEqual({
      label: '高负载',
      color: 'orange',
      tone: 'high',
    });
    expect(getMemoryPressureMeta('critical')).toEqual({
      label: '告急',
      color: 'error',
      tone: 'critical',
    });
    expect(getMemoryPressureMeta(undefined).label).toBe('正常');

    expect(getBrowserStateMeta('busy')).toEqual({ label: '忙碌', color: 'processing' });
    expect(getBrowserStateMeta('waiting_manual')).toEqual({
      label: '待人工验证',
      color: 'warning',
    });
    expect(getBrowserStateMeta('idle')).toEqual({ label: '空闲', color: 'default' });

    expect(formatMb(434.6)).toBe('435 MB');
    expect(formatMb(0)).toBe('0 MB');
    expect(formatMb(-1)).toBe('-');
    expect(formatMb(null)).toBe('-');

    expect(
      formatMemoryUsageSummary({
        available: true,
        used_mb: 1200.4,
        limit_mb: 4096.0,
        usage_percent: 29.3,
      }),
    ).toBe('内存 1200 MB / 4096 MB (29%)');
    expect(formatMemoryUsageSummary({ available: false, used_mb: 0, limit_mb: 0 })).toBeNull();
    expect(formatMemoryUsageSummary(null)).toBeNull();

    expect(formatIdleDuration(42)).toBe('42s');
    expect(formatIdleDuration(180)).toBe('3m');
    expect(formatIdleDuration(3600)).toBe('1h');
    expect(formatIdleDuration(5400)).toBe('1h 30m');
    expect(formatIdleDuration(-10)).toBe('-');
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
    expect(getAccountStatusMeta('abandoned')).toEqual({ label: '废弃号', color: 'gold' });

    expect(getSubscriptionMeta('ultra')).toEqual({ label: 'Ultra', color: 'purple' });
    expect(getSubscriptionMeta('free')).toEqual({ label: 'Free', color: 'default' });
    expect(getSubscriptionMeta('')).toBeNull();

    expect(buildAccountSearchRoute('user+1@example.com')).toBe(
      '/accounts?search=user%2B1%40example.com',
    );
    expect(buildAccountSearchRoute('')).toBe('/accounts');
  });
});
