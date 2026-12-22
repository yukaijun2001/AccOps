import { describe, expect, it } from 'vitest';

import { getAccountRegionMeta } from './regionUtils';

describe('getAccountRegionMeta', () => {
  it('recognizes verified native US without payment profile', () => {
    const meta = getAccountRegionMeta({
      regionCode: 'US',
      regionSource: 'verified',
      regionProfileId: '9237-3412-5961',
    });
    expect(meta.label).toBe('美区 US');
    expect(meta.color).toBe('success');
    expect(meta.isManual).toBe(false);
    expect(meta.tooltip).toContain('实测确认');
    expect(meta.tooltip).toContain('9237-3412-5961');
  });

  it('distinguishes manual US mark from verified US via isManual and tooltip', () => {
    const meta = getAccountRegionMeta({
      regionCode: 'US',
      regionSource: 'manual',
    });
    expect(meta.label).toBe('美区 US');
    expect(meta.color).toBe('success');
    expect(meta.isManual).toBe(true);
    expect(meta.tooltip).toContain('手动标记');
  });

  it('reports non-US, no_profile, configured, failed, and unknown cleanly', () => {
    expect(
      getAccountRegionMeta({ regionCode: 'VN', regionSource: 'verified' }),
    ).toMatchObject({ label: '地区 VN', color: 'warning', kind: 'non_us' });

    expect(
      getAccountRegionMeta({ regionCode: 'NONE', regionSource: 'verified' }),
    ).toMatchObject({ label: '无付款资料', color: 'warning', kind: 'no_profile' });

    expect(
      getAccountRegionMeta({ paymentStatus: 'configured', paymentCountry: 'US' }),
    ).toMatchObject({ label: '待切换', color: 'processing', kind: 'configured' });

    expect(
      getAccountRegionMeta({ paymentStatus: 'failed', paymentCountry: 'US' }),
    ).toMatchObject({ label: '改区失败', color: 'error', kind: 'failed' });

    expect(getAccountRegionMeta({})).toMatchObject({
      label: '地区未知',
      color: 'default',
      kind: 'unknown',
    });
  });

  it('falls back to legacy paymentCountry when paymentStatus is verified', () => {
    expect(
      getAccountRegionMeta({ paymentCountry: 'US', paymentStatus: 'verified' }),
    ).toMatchObject({ label: '美区 US', color: 'success', isManual: false });
  });
});
