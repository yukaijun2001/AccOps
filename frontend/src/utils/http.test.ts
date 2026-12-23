import { AxiosError, AxiosHeaders } from 'axios';
import { describe, expect, it } from 'vitest';

import { getErrorMessage, getHttpStatus, isBrowserPoolBusyError } from './http';

function makeAxiosError(status: number, data: unknown): AxiosError {
  return new AxiosError(
    `Request failed with status code ${status}`,
    'ERR_BAD_REQUEST',
    undefined,
    undefined,
    {
      status,
      statusText: 'Error',
      headers: {},
      config: { headers: new AxiosHeaders() },
      data,
    },
  );
}

describe('http error helpers', () => {
  it('extracts string detail and recognizes HTTP 429 pool busy errors', () => {
    const err = makeAxiosError(429, {
      detail: '浏览器并发数已达上限 (3/3)，请稍候',
    });
    expect(getHttpStatus(err)).toBe(429);
    expect(isBrowserPoolBusyError(err)).toBe(true);
    expect(getErrorMessage(err, '启动失败')).toBe('浏览器并发数已达上限 (3/3)，请稍候');
  });

  it('handles structured detail objects and fallback 429 messages', () => {
    const structuredMsg = makeAxiosError(429, {
      detail: { error_code: 'memory_pressure', message: '容器内存告急 (92%)' },
    });
    expect(isBrowserPoolBusyError(structuredMsg)).toBe(true);
    expect(getErrorMessage(structuredMsg, '启动失败')).toBe('容器内存告急 (92%)');

    const structuredCodeOnly = makeAxiosError(429, {
      detail: { code: 'browser_pool_full' },
    });
    expect(getErrorMessage(structuredCodeOnly, '启动失败')).toContain('浏览器并发数已达上限');

    const bare429 = makeAxiosError(429, {});
    expect(getErrorMessage(bare429, '启动失败')).toContain('浏览器并发已满或容器内存压力过高');

    const err400 = makeAxiosError(400, { detail: '配置不存在' });
    expect(isBrowserPoolBusyError(err400)).toBe(false);
    expect(getErrorMessage(err400, '失败')).toBe('配置不存在');
  });
});
