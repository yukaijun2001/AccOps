import { useEffect } from 'react'

export const BROWSER_STATUS_POLL_INTERVAL_MS = 15_000

/**
 * 在页面重新获得焦点/可见时及存在运行中浏览器时定期同步后端浏览器运行态，
 * 避免后端空闲回收、LRU 淘汰或进程异常退出后前端仍停留在「浏览器运行中」。
 */
export function useBrowserStatusSync(
  loadBrowserStatus: () => Promise<void> | void,
  hasRunningBrowsers: boolean,
  intervalMs: number = BROWSER_STATUS_POLL_INTERVAL_MS,
): void {
  useEffect(() => {
    const handleFocus = () => {
      void loadBrowserStatus()
    }
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        void loadBrowserStatus()
      }
    }

    window.addEventListener('focus', handleFocus)
    document.addEventListener('visibilitychange', handleVisibilityChange)
    return () => {
      window.removeEventListener('focus', handleFocus)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [loadBrowserStatus])

  useEffect(() => {
    if (!hasRunningBrowsers) {
      return
    }

    const timer = setInterval(() => {
      if (document.visibilityState !== 'hidden') {
        void loadBrowserStatus()
      }
    }, intervalMs)

    return () => {
      clearInterval(timer)
    }
  }, [hasRunningBrowsers, intervalMs, loadBrowserStatus])
}
