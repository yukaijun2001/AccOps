import { describe, expect, it } from 'vitest';

import { formatImportTruncationHint } from './importResult';

describe('formatImportTruncationHint', () => {
  it('returns null when details are not truncated', () => {
    expect(formatImportTruncationHint(null)).toBeNull();
    expect(
      formatImportTruncationHint({
        success: 10,
        skipped: 0,
        failed: 0,
        details_truncated: false,
        details: [],
      }),
    ).toBeNull();
  });

  it('formats a clear hint using total_lines or total_details when truncated', () => {
    const hintWithTotalLines = formatImportTruncationHint({
      success: 450,
      skipped: 30,
      failed: 20,
      total_lines: 500,
      details_truncated: true,
      details: new Array(200).fill({ email: 'a@b.com', status: 'success' }),
    });
    expect(hintWithTotalLines).toContain('共处理 500 条');
    expect(hintWithTotalLines).toContain('前 200 条');

    const hintWithTotalDetails = formatImportTruncationHint({
      success: 300,
      skipped: 0,
      failed: 0,
      total_details: 300,
      details_truncated: true,
      details: new Array(100).fill({ email: 'a@b.com', status: 'success' }),
    });
    expect(hintWithTotalDetails).toContain('共处理 300 条');
    expect(hintWithTotalDetails).toContain('前 100 条');
  });
});
