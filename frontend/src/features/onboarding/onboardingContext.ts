import { createContext, useContext } from 'react'

import type { OnboardingState, SelfCheckResult } from '@/api/onboarding'
import type { OnboardingDrawerTab } from './onboardingUtils'

export interface OnboardingContextValue {
  state: OnboardingState | null
  loading: boolean
  selfChecking: boolean
  selfCheckResult: SelfCheckResult | null
  updatingDismissed: boolean
  drawerOpen: boolean
  drawerTab: OnboardingDrawerTab
  tourOpen: boolean
  refresh: (opts?: { silent?: boolean }) => Promise<void>
  runSelfCheck: () => Promise<SelfCheckResult | null>
  setDismissed: (dismissed: boolean) => Promise<void>
  openDrawer: (tab?: OnboardingDrawerTab) => void
  closeDrawer: () => void
  setDrawerTab: (tab: OnboardingDrawerTab) => void
  startTour: () => void
  closeTour: () => void
  openRemoteDesktop: () => void
}

export const OnboardingContext = createContext<OnboardingContextValue | null>(null)

export function useOnboarding(): OnboardingContextValue {
  const ctx = useContext(OnboardingContext)
  if (!ctx) {
    throw new Error('useOnboarding must be used inside OnboardingProvider')
  }
  return ctx
}
