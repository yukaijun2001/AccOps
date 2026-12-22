import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { App } from 'antd'
import { useLocation } from 'react-router-dom'

import {
  getOnboardingState,
  runOnboardingSelfCheck,
  updateOnboardingState,
  type OnboardingState,
  type SelfCheckResult,
} from '@/api/onboarding'
import { useAutomationEvents } from '@/contexts/automationContext'
import { getErrorMessage } from '@/utils/http'
import { OnboardingContext, type OnboardingContextValue } from './onboardingContext'
import type { OnboardingDrawerTab } from './onboardingUtils'

interface OnboardingProviderProps {
  children: React.ReactNode
  onBeforeStartTour?: () => void
  onOpenRemoteDesktop: () => void
}

export const OnboardingProvider: React.FC<OnboardingProviderProps> = ({
  children,
  onBeforeStartTour,
  onOpenRemoteDesktop,
}) => {
  const { message } = App.useApp()
  const location = useLocation()
  const [state, setState] = useState<OnboardingState | null>(null)
  const [loading, setLoading] = useState(true)
  const [selfChecking, setSelfChecking] = useState(false)
  const [selfCheckResult, setSelfCheckResult] = useState<SelfCheckResult | null>(null)
  const [updatingDismissed, setUpdatingDismissed] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [drawerTab, setDrawerTab] = useState<OnboardingDrawerTab>('checklist')
  const [tourOpen, setTourOpen] = useState(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const refresh = useCallback(async (opts?: { silent?: boolean }) => {
    if (!opts?.silent) {
      setLoading(true)
    }
    try {
      const { data } = await getOnboardingState()
      if (mountedRef.current) {
        setState(data)
      }
    } catch {
      // 引导状态属于辅助信息，拉取失败不打断核心业务
    } finally {
      if (mountedRef.current) {
        setLoading(false)
      }
    }
  }, [])

  useEffect(() => {
    void refresh({ silent: state !== null })
    // 路由切换时静默同步进度，确保刚导完号/建完组回到仪表盘立即打勾
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.pathname])

  useAutomationEvents({
    onSuccess: () => {
      void refresh({ silent: true })
    },
  })

  const runSelfCheck = useCallback(async (): Promise<SelfCheckResult | null> => {
    setSelfChecking(true)
    try {
      const { data } = await runOnboardingSelfCheck()
      if (mountedRef.current) {
        setSelfCheckResult(data)
        setState(data.onboarding)
        if (data.ok) {
          message.success('环境与 Google 连通性检查全部通过！')
        } else {
          message.warning('有检查项未通过，请查看下方排查建议')
        }
      }
      return data
    } catch (err) {
      if (mountedRef.current) {
        message.error(getErrorMessage(err, '环境检测失败，请稍后重试'))
      }
      return null
    } finally {
      if (mountedRef.current) {
        setSelfChecking(false)
      }
    }
  }, [message])

  const setDismissed = useCallback(async (dismissed: boolean) => {
    setUpdatingDismissed(true)
    try {
      const { data } = await updateOnboardingState(dismissed)
      if (mountedRef.current) {
        setState(data)
        message.info(
          dismissed
            ? '已收起仪表盘引导，随时可点右上角「使用引导」重新打开'
            : '已恢复在仪表盘显示新手上手卡片',
        )
      }
    } catch (err) {
      if (mountedRef.current) {
        message.error(getErrorMessage(err, '保存引导设置失败'))
      }
    } finally {
      if (mountedRef.current) {
        setUpdatingDismissed(false)
      }
    }
  }, [message])

  const openDrawer = useCallback((tab: OnboardingDrawerTab = 'checklist') => {
    setDrawerTab(tab)
    setDrawerOpen(true)
    void refresh({ silent: true })
  }, [refresh])

  const closeDrawer = useCallback(() => {
    setDrawerOpen(false)
  }, [])

  const startTour = useCallback(() => {
    setDrawerOpen(false)
    onBeforeStartTour?.()
    // 等待抽屉关闭与侧栏展开动画稳定后再打开 Tour，避免高亮框偏移
    window.setTimeout(() => {
      if (mountedRef.current) {
        setTourOpen(true)
      }
    }, 250)
  }, [onBeforeStartTour])

  const closeTour = useCallback(() => {
    setTourOpen(false)
  }, [])

  const value = useMemo<OnboardingContextValue>(
    () => ({
      state,
      loading,
      selfChecking,
      selfCheckResult,
      updatingDismissed,
      drawerOpen,
      drawerTab,
      tourOpen,
      refresh,
      runSelfCheck,
      setDismissed,
      openDrawer,
      closeDrawer,
      setDrawerTab,
      startTour,
      closeTour,
      openRemoteDesktop: onOpenRemoteDesktop,
    }),
    [
      state,
      loading,
      selfChecking,
      selfCheckResult,
      updatingDismissed,
      drawerOpen,
      drawerTab,
      tourOpen,
      refresh,
      runSelfCheck,
      setDismissed,
      openDrawer,
      closeDrawer,
      startTour,
      closeTour,
      onOpenRemoteDesktop,
    ],
  )

  return (
    <OnboardingContext.Provider value={value}>
      {children}
    </OnboardingContext.Provider>
  )
}
