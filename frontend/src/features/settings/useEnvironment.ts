import { useEffect, useState } from 'react'
import { getErrorMessage } from '@/utils/http'

// 初始化页和登录后的设置页分别加载，只有后者需要认证。
export function useEnvironment<T>(load: (signal: AbortSignal) => Promise<{ data: T }>) {
  const [data, setData] = useState<T>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    load(signal).then(({ data }) => {
      if (!signal.aborted) setData(data)
    }).catch((err: unknown) => {
      if (!signal.aborted) setError(getErrorMessage(err, '无法连接服务器'))
    })
    return () => controller.abort()
  }, [load, attempt])

  function retry() {
    setError('')
    setData(undefined)
    setAttempt((n) => n + 1)
  }

  return { data, setData, error, retry }
}
