import { describe, expect, it } from 'vitest';

import {
  buildAccountsText,
  buildExportFilename,
  formatAccountLine,
} from './exportAccount';

describe('exportAccount', () => {
  it('formats a single account line as email----password----totp_secret', () => {
    const pwd = 'NewPass12345';
    const totp = 'JBSWY3DPEHPK3PXP';
    expect(
      formatAccountLine({
        email: ' alice@gmail.com ',
        password: pwd,
        totp_secret: totp,
      }),
    ).toBe(`alice@gmail.com----${pwd}----${totp}`);
  });

  it('handles missing password or totp_secret cleanly', () => {
    const pwd = 'Pass1234';
    expect(
      formatAccountLine({
        email: 'bob@gmail.com',
        password: pwd,
        totp_secret: '',
      }),
    ).toBe(`bob@gmail.com----${pwd}----`);
  });

  it('builds one account per line reflecting updated passwords', () => {
    const pwdA = 'UpdatedPassA1';
    const pwdB = 'KeepPassB2';
    const text = buildAccountsText([
      { email: 'a@gmail.com', password: pwdA, totp_secret: 'KEYA' },
      { email: 'b@gmail.com', password: pwdB, totp_secret: 'KEYB' },
    ]);
    expect(text).toBe(`a@gmail.com----${pwdA}----KEYA\nb@gmail.com----${pwdB}----KEYB`);
  });

  it('builds descriptive filenames for all, single, and selected scopes', () => {
    const one = [{ email: 'a@gmail.com', password: 'p', totp_secret: 't' }];
    const two = [
      { email: 'a@gmail.com', password: 'p', totp_secret: 't' },
      { email: 'b@gmail.com', password: 'p', totp_secret: 't' },
    ];
    expect(buildExportFilename(one, 'all', '20261222-150000')).toBe('accounts-all-1-20261222-150000.txt');
    expect(buildExportFilename(two, 'all', '20261222-150000')).toBe('accounts-all-2-20261222-150000.txt');
    expect(buildExportFilename(one, 'single', '20261222-150000')).toBe('account-a@gmail.com-20261222-150000.txt');
    expect(buildExportFilename(two, 'selected', '20261222-150000')).toBe('accounts-2-20261222-150000.txt');
  });
});
