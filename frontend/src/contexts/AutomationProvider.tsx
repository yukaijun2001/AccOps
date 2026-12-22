import { App } from 'antd'
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react'

import { config } from '@/config'
import { cancelAutomationJob, getAutomationJobs } from '@/api/automation'
import {
  createAccountOpState,
  jobSnapshotToOpState,
  mergeAutomationStep,
  updateAccountOpState,
  type AccountOpState,
  type AutomationJobSnapshot,
  type AutomationJobStatus,
  type StepMsg,
} from '@/types/automation'

import {
  AutomationControlContext,
  AutomationStateContext,
  type AutomationControlValue,
  type AutomationEventHandlers,
  type AutomationStateValue,
} from './automationContext'

const WS_URL = `${config.wsBaseUrl}/api/v1/ws/automation`

const DEFAULT_SUCCESS_MSG = '操作成功'
const DEFAULT_FAIL_MSG = '操作失败'
const DEFAULT_ERROR_MSG = '操作异常'
const WS_CONNECTION_FAILED_MSG = 'WebSocket 连接失败'
const MAX_RESUBSCRIBE_ATTEMPTS = 3

interface WsConnection {
  ws: WebSocket
  opKey: string
  accountId: number
  jobId?: string
  opened: boolean
  settled: boolean
}

function appendStep(current: AccountOpState, step: StepMsg): AccountOpState {
  return { ...current, steps: mergeAutomationStep(current.steps, step) }
}

function parseSnapshotMessage(data: StepMsg, fallbackAccountId: number, fallbackOpKey: string): AutomationJobSnapshot {
  const status = (data.status as AutomationJobStatus | undefined) ?? 'running'
  return {
    job_id: data.job_id ?? '',
    account_id: data.account_id ?? fallbackAccountId,
    action: data.action ?? fallbackOpKey,
    op_key: data.op_key ?? data.action ?? fallbackOpKey,
    status,
    steps: Array.isArray(data.steps) ? data.steps : [],
    result: data.result ?? null,
    started_at: data.started_at ?? 0,
    finished_at: data.finished_at ?? null,
  }
}

export function AutomationProvider({ children }: { children: ReactNode }) {
  const { message: msg } = App.useApp()
  const [opStates, setOpStates] = useState<Record<number, AccountOpState>>({})
  const connectionsRef = useRef<Map<number, WsConnection>>(new Map())
  const reconnectTimersRef = useRef<Map<number, ReturnType<typeof setTimeout>>>(new Map())
  const unmountingRef = useRef(false)
  const listenersRef = useRef<Set<AutomationEventHandlers>>(new Set())

  useEffect(() => {
    unmountingRef.current = false
    const connections = connectionsRef.current
    const reconnectTimers = reconnectTimersRef.current
    return () => {
      unmountingRef.current = true
      for (const timer of reconnectTimers.values()) {
        clearTimeout(timer)
      }
      reconnectTimers.clear()
      for (const conn of connections.values()) {
        conn.settled = true
        conn.ws.close()
      }
      connections.clear()
    }
  }, [])

  const patchOpState = useCallback((accountId: number, patch: Partial<AccountOpState>) => {
    setOpStates((previous) => updateAccountOpState(previous, accountId, patch))
  }, [])

  const subscribe = useCallback((handlers: AutomationEventHandlers) => {
    listenersRef.current.add(handlers)
    return () => {
      listenersRef.current.delete(handlers)
    }
  }, [])

  /** 把事件分发给所有当前订阅者；method 不存在时跳过 */
  const fanOut = useCallback(<K extends keyof AutomationEventHandlers>(
    method: K,
    invoke: (handler: NonNullable<AutomationEventHandlers[K]>) => void,
  ) => {
    for (const listener of listenersRef.current) {
      const fn = listener[method]
      if (fn) invoke(fn as NonNullable<AutomationEventHandlers[K]>)
    }
  }, [])

  const handleStep = useCallback(
    (accountId: number, trackKey: string, data: StepMsg) => {
      setOpStates((previous) => {
        const current = previous[accountId] ?? createAccountOpState(trackKey)
        return { ...previous, [accountId]: appendStep(current, data) }
      })
      fanOut('onStep', (fn) => fn(accountId, data))
    },
    [fanOut],
  )

  const handleResult = useCallback(
    (accountId: number, trackKey: string, data: StepMsg) => {
      const success = data.success ?? false
      const message = data.message ?? (success ? DEFAULT_SUCCESS_MSG : DEFAULT_FAIL_MSG)
      patchOpState(accountId, {
        runningOpKey: null,
        lastOpKey: trackKey,
        resultMsg: message,
        resultSuccess: success,
        resultErrorCode: data.error_code ?? null,
        resultExtra: data.extra ?? null,
      })
      if (success) {
        msg.success(message)
        fanOut('onSuccess', (fn) => fn(trackKey, message, accountId))
      } else {
        msg.warning(message)
        fanOut('onFail', (fn) => fn(trackKey, message, accountId))
      }
    },
    [fanOut, msg, patchOpState],
  )

  const handleErrorMessage = useCallback(
    (accountId: number, trackKey: string, message: string) => {
      patchOpState(accountId, {
        runningOpKey: null,
        lastOpKey: trackKey,
        resultMsg: message,
        resultSuccess: false,
        resultErrorCode: null,
        resultExtra: null,
      })
      msg.error(message)
      fanOut('onError', (fn) => fn(trackKey, message, accountId))
    },
    [fanOut, msg, patchOpState],
  )

  /** 派发一条 WS 消息到对应处理器；不属于已知类型则忽略 */
  const dispatchWsMessage = useCallback(
    (accountId: number, trackKey: string, conn: WsConnection, data: StepMsg) => {
      if (data.type === 'snapshot') {
        const snapshot = parseSnapshotMessage(data, accountId, trackKey)
        const resolvedKey = snapshot.op_key || trackKey
        conn.opKey = resolvedKey
        if (snapshot.job_id) {
          conn.jobId = snapshot.job_id
        }
        const nextState = jobSnapshotToOpState(snapshot)
        setOpStates((previous) => ({
          ...previous,
          [accountId]: nextState,
        }))
        if (snapshot.status !== 'running') {
          conn.settled = true
          if (snapshot.result) {
            if (snapshot.result.type === 'error') {
              handleErrorMessage(
                accountId,
                resolvedKey,
                snapshot.result.message ?? DEFAULT_ERROR_MSG,
              )
            } else {
              handleResult(accountId, resolvedKey, snapshot.result)
            }
          }
          conn.ws.close()
          if (connectionsRef.current.get(accountId) === conn) {
            connectionsRef.current.delete(accountId)
          }
        }
        return
      }
      if (data.type === 'noop') {
        conn.settled = true
        patchOpState(accountId, { runningOpKey: null })
        conn.ws.close()
        if (connectionsRef.current.get(accountId) === conn) {
          connectionsRef.current.delete(accountId)
        }
        return
      }
      if (data.type === 'step') {
        handleStep(accountId, conn.opKey || trackKey, data)
        return
      }
      conn.settled = true
      if (data.type === 'result') {
        handleResult(accountId, conn.opKey || trackKey, data)
      } else if (data.type === 'error') {
        handleErrorMessage(accountId, conn.opKey || trackKey, data.message ?? DEFAULT_ERROR_MSG)
      }
      conn.ws.close()
      if (connectionsRef.current.get(accountId) === conn) {
        connectionsRef.current.delete(accountId)
      }
    },
    [handleStep, handleResult, handleErrorMessage, patchOpState],
  )

  const clearReconnectTimer = useCallback((accountId: number) => {
    const existingTimer = reconnectTimersRef.current.get(accountId)
    if (existingTimer) {
      clearTimeout(existingTimer)
      reconnectTimersRef.current.delete(accountId)
    }
  }, [])

  const subscribeJob = useCallback(
    (accountId: number, trackKey: string, jobId?: string, attempt = 0) => {
      const openSubscription = (currentKey: string, currentJobId: string | undefined, currentAttempt: number) => {
        if (unmountingRef.current) return
        clearReconnectTimer(accountId)

        const existing = connectionsRef.current.get(accountId)
        if (existing) {
          existing.settled = true
          existing.ws.close()
          connectionsRef.current.delete(accountId)
        }

        const token = localStorage.getItem('token') ?? ''
        if (!token) return
        const ws = new WebSocket(`${WS_URL}?token=${token}`)
        const conn: WsConnection = {
          ws,
          opKey: currentKey,
          accountId,
          jobId: currentJobId,
          opened: false,
          settled: false,
        }
        connectionsRef.current.set(accountId, conn)

        ws.onopen = () => {
          conn.opened = true
          const payload: Record<string, unknown> = {
            action: 'subscribe',
            account_id: accountId,
          }
          if (currentJobId) payload.job_id = currentJobId
          ws.send(JSON.stringify(payload))
        }

        ws.onmessage = (event) => {
          let data: StepMsg
          try {
            data = JSON.parse(event.data) as StepMsg
          } catch {
            return
          }
          dispatchWsMessage(accountId, currentKey, conn, data)
        }

        ws.onerror = () => {
          // 由 onclose 统一处理重连或终态报错，避免重复触发
        }

        ws.onclose = () => {
          if (connectionsRef.current.get(accountId) === conn) {
            connectionsRef.current.delete(accountId)
          }
          if (conn.settled || unmountingRef.current) return
          if (currentAttempt < MAX_RESUBSCRIBE_ATTEMPTS) {
            const delay = 800 * (currentAttempt + 1)
            const timer = setTimeout(() => {
              reconnectTimersRef.current.delete(accountId)
              openSubscription(conn.opKey, conn.jobId, currentAttempt + 1)
            }, delay)
            reconnectTimersRef.current.set(accountId, timer)
          } else {
            handleErrorMessage(accountId, conn.opKey, WS_CONNECTION_FAILED_MSG)
          }
        }
      }

      openSubscription(trackKey, jobId, attempt)
    },
    [clearReconnectTimer, dispatchWsMessage, handleErrorMessage],
  )

  // 页面初始化/刷新后，拉取服务端托管任务并自动重连正在执行的任务流
  useEffect(() => {
    let cancelled = false
    void getAutomationJobs()
      .then(({ data }) => {
        if (cancelled || !data?.jobs?.length) return
        setOpStates((previous) => {
          const next = { ...previous }
          for (const job of data.jobs) {
            if (connectionsRef.current.has(job.account_id)) continue
            next[job.account_id] = jobSnapshotToOpState(job)
          }
          return next
        })
        for (const job of data.jobs) {
          if (job.status === 'running' && !connectionsRef.current.has(job.account_id)) {
            subscribeJob(job.account_id, job.op_key || job.action, job.job_id)
          }
        }
      })
      .catch(() => {
        // 恢复失败不阻断页面正常渲染
      })
    return () => {
      cancelled = true
    }
  }, [subscribeJob])

  const execute = useCallback(
    (accountId: number, action: string, extra: Record<string, string> = {}, opKey?: string) => {
      clearReconnectTimer(accountId)
      const existing = connectionsRef.current.get(accountId)
      if (existing) {
        existing.settled = true
        existing.ws.close()
        connectionsRef.current.delete(accountId)
      }

      const trackKey = opKey ?? action
      const token = localStorage.getItem('token') ?? ''
      const ws = new WebSocket(`${WS_URL}?token=${token}`)
      const conn: WsConnection = {
        ws,
        opKey: trackKey,
        accountId,
        opened: false,
        settled: false,
      }
      connectionsRef.current.set(accountId, conn)

      setOpStates((previous) => ({
        ...previous,
        [accountId]: createAccountOpState(trackKey),
      }))

      ws.onopen = () => {
        conn.opened = true
        ws.send(JSON.stringify({ action, account_id: accountId, op_key: trackKey, ...extra }))
      }

      ws.onmessage = (event) => {
        let data: StepMsg
        try {
          data = JSON.parse(event.data) as StepMsg
        } catch {
          return
        }
        dispatchWsMessage(accountId, trackKey, conn, data)
      }

      ws.onerror = () => {
        // 由 onclose 统一处理重连或终态报错
      }

      ws.onclose = () => {
        if (connectionsRef.current.get(accountId) === conn) {
          connectionsRef.current.delete(accountId)
        }
        if (conn.settled || unmountingRef.current) return
        if (conn.opened) {
          // 任务已发往服务端，WS 意外断开时自动切入 subscribe 接回日志流
          const timer = setTimeout(() => {
            reconnectTimersRef.current.delete(accountId)
            subscribeJob(accountId, conn.opKey, conn.jobId, 0)
          }, 800)
          reconnectTimersRef.current.set(accountId, timer)
        } else {
          handleErrorMessage(accountId, trackKey, WS_CONNECTION_FAILED_MSG)
        }
      }
    },
    [clearReconnectTimer, dispatchWsMessage, handleErrorMessage, subscribeJob],
  )

  const cancel = useCallback((accountId?: number) => {
    if (accountId !== undefined) {
      const conn = connectionsRef.current.get(accountId)
      if (conn && conn.ws.readyState === WebSocket.OPEN) {
        conn.ws.send(JSON.stringify({ action: 'cancel' }))
      }
      void cancelAutomationJob(accountId).catch(() => {})
      return
    }
    const targetIds = new Set<number>()
    for (const conn of connectionsRef.current.values()) {
      targetIds.add(conn.accountId)
      if (conn.ws.readyState === WebSocket.OPEN) {
        conn.ws.send(JSON.stringify({ action: 'cancel' }))
      }
    }
    for (const id of targetIds) {
      void cancelAutomationJob(id).catch(() => {})
    }
  }, [])

  const resetOpState = useCallback((accountId: number, runningOpKey: string) => {
    setOpStates((previous) => ({
      ...previous,
      [accountId]: createAccountOpState(runningOpKey),
    }))
  }, [])

  // control 部分稳定引用，不随 opStates 变化
  const controlValue = useMemo<AutomationControlValue>(
    () => ({ execute, cancel, subscribe, setOpState: patchOpState, resetOpState }),
    [execute, cancel, subscribe, patchOpState, resetOpState],
  )

  // state 部分随 opStates 变化触发订阅它的消费方重渲染
  const stateValue = useMemo<AutomationStateValue>(
    () => ({ opStates }),
    [opStates],
  )

  return (
    <AutomationControlContext.Provider value={controlValue}>
      <AutomationStateContext.Provider value={stateValue}>
        {children}
      </AutomationStateContext.Provider>
    </AutomationControlContext.Provider>
  )
}
