import { useEffect, useState } from 'react'

import { getBrowserPageState, type BrowserPageState } from '@/api/browser'

export type ManualResumeAction = 'password-change' | 'signout-others'

export interface ManualResumeCandidate {
  accountId: number
  profileId: number
  action: ManualResumeAction
}

const READY_STAGES = new Set([
  'password',
  'password_form',
  'ready',
])

const READY_FLOWS: Record<ManualResumeAction, Set<string>> = {
  'password-change': new Set(['password_change', 'logged_in']),
  'signout-others': new Set(['device_signout', 'logged_in']),
}

/**
 * 旧批次项只能记录“上次自动流程失败了”，无法感知用户已在 noVNC 中完成登录。
 * 这里以浏览器实时页面为准，把确实已恢复到可续跑页面的账号标为就绪，避免继续
 * 显示成“需人工验证”。这里不自动发起任务，仍由用户点击按钮确认。
 */
export function isManualPageReady(
  pageState: BrowserPageState | null | undefined,
  action: ManualResumeAction,
): boolean {
  if (
    !pageState?.running
    || pageState.needs_manual
    || !pageState.can_auto_resume
    || !READY_STAGES.has(pageState.stage)
  ) {
    return false
  }
  if (pageState.flow === 'abandoned') return false
  return READY_FLOWS[action].has(pageState.flow) || pageState.recommended_action === action
}

export function useManualResumeReadiness(
  candidates: ManualResumeCandidate[],
): Set<number> {
  const signature = candidates
    .map((item) => `${item.accountId}:${item.profileId}:${item.action}`)
    .sort()
    .join('|')
  const [readyIds, setReadyIds] = useState<Set<number>>(() => new Set())

  useEffect(() => {
    if (signature === '') {
      setReadyIds((previous) => (previous.size === 0 ? previous : new Set()))
      return
    }

    let cancelled = false
    const entries = signature.split('|').map((value) => {
      const [accountId, profileId, action] = value.split(':')
      return {
        accountId: Number(accountId),
        profileId: Number(profileId),
        action: action as ManualResumeAction,
      } satisfies ManualResumeCandidate
    })

    const poll = async () => {
      const results = await Promise.allSettled(
        entries.map((entry) => getBrowserPageState(entry.profileId)),
      )
      if (cancelled) return
      const next = new Set<number>()
      results.forEach((result, index) => {
        if (
          result.status === 'fulfilled'
          && isManualPageReady(result.value.data, entries[index].action)
        ) {
          next.add(entries[index].accountId)
        }
      })
      setReadyIds((previous) => {
        if (
          previous.size === next.size
          && Array.from(previous).every((accountId) => next.has(accountId))
        ) {
          return previous
        }
        return next
      })
    }

    void poll()
    const timer = setInterval(() => {
      void poll()
    }, 2500)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [signature])

  return readyIds
}
