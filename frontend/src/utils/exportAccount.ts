import type { Account } from '@/types';

const SEPARATOR = '----';

export type ExportableAccount = Pick<Account, 'email' | 'password' | 'totp_secret'>;
export type ExportAccountScope = 'all' | 'selected' | 'filtered' | 'single';

export function formatAccountLine(account: ExportableAccount): string {
  return [
    (account.email ?? '').trim(),
    account.password ?? '',
    account.totp_secret ?? '',
  ].join(SEPARATOR);
}

export function buildAccountsText(accounts: ReadonlyArray<ExportableAccount>): string {
  return accounts.map(formatAccountLine).join('\n');
}

function buildTimestamp(): string {
  const d = new Date();
  const pad = (n: number) => n.toString().padStart(2, '0');
  return (
    d.getFullYear().toString() +
    pad(d.getMonth() + 1) +
    pad(d.getDate()) +
    '-' +
    pad(d.getHours()) +
    pad(d.getMinutes()) +
    pad(d.getSeconds())
  );
}

const MAX_EMAIL_IN_FILENAME = 60;

function sanitizeFilenamePart(value: string): string {
  return value.replace(/[\\/:*?"<>|]/g, '_').slice(0, MAX_EMAIL_IN_FILENAME);
}

export function buildExportFilename(
  accounts: ReadonlyArray<ExportableAccount>,
  scope: ExportAccountScope = 'selected',
  timestamp: string = buildTimestamp(),
): string {
  if (scope === 'all') {
    return `accounts-all-${accounts.length}-${timestamp}.txt`;
  }
  if (accounts.length === 1 && (scope === 'single' || scope === 'selected')) {
    return `account-${sanitizeFilenamePart(accounts[0].email)}-${timestamp}.txt`;
  }
  return `accounts-${accounts.length}-${timestamp}.txt`;
}

export function downloadAccountsTxt(
  accounts: ReadonlyArray<ExportableAccount>,
  options?: { scope?: ExportAccountScope },
): void {
  if (accounts.length === 0) {
    return;
  }
  const text = buildAccountsText(accounts);
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const filename = buildExportFilename(accounts, options?.scope);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  // Safari < 15 在同步帧 revoke 偶发取消下载，给浏览器一点时间派发下载事件
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
