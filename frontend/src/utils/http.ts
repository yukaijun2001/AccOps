import axios from 'axios'

const RATE_LIMIT_CODE_MESSAGES: Record<string, string> = {
  browser_pool_full:
    '浏览器并发数已达上限，请等待当前任务结束、回收空闲浏览器，或在系统设置中调高上限',
  memory_pressure:
    '容器可用内存已达临界水位，暂无法启动新浏览器；请等待当前任务结束或回收空闲浏览器',
}

export function getHttpStatus(error: unknown): number | undefined {
  if (axios.isAxiosError(error)) {
    return error.response?.status
  }
  return undefined
}

export function isBrowserPoolBusyError(error: unknown): boolean {
  if (!axios.isAxiosError(error)) {
    return false
  }
  if (error.response?.status === 429) {
    return true
  }
  const data = error.response?.data as Record<string, unknown> | undefined
  const detail = data?.detail
  const code =
    (typeof data?.error_code === 'string' && data.error_code) ||
    (typeof detail === 'object' && detail !== null
      ? ((detail as Record<string, unknown>).error_code ??
        (detail as Record<string, unknown>).code)
      : undefined)
  return code === 'browser_pool_full' || code === 'memory_pressure'
}

export function getErrorMessage(error: unknown, fallback: string): string {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data as Record<string, unknown> | undefined
    const detail = data?.detail

    if (typeof detail === 'string' && detail.trim()) {
      return detail
    }
    if (typeof detail === 'object' && detail !== null) {
      const detailObj = detail as Record<string, unknown>
      if (typeof detailObj.message === 'string' && detailObj.message.trim()) {
        return detailObj.message
      }
      const code = detailObj.error_code ?? detailObj.code
      if (typeof code === 'string' && RATE_LIMIT_CODE_MESSAGES[code]) {
        return RATE_LIMIT_CODE_MESSAGES[code]
      }
    }
    if (typeof data?.error_code === 'string' && RATE_LIMIT_CODE_MESSAGES[data.error_code]) {
      return RATE_LIMIT_CODE_MESSAGES[data.error_code]
    }
    if (error.response?.status === 429) {
      return '浏览器并发已满或容器内存压力过高，请稍候重试或在系统设置中回收空闲浏览器'
    }
  }

  if (error instanceof Error && error.message.trim()) {
    return error.message
  }

  return fallback
}
