import { App, Modal } from 'antd'
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  clearAccountStatus,
  createBrowserProfile,
  discoverFamily,
  downloadOAuthCredential,
  getAvailableAccounts,
  getBrowserProfiles,
  getGroup,
  getOAuthCredential,
  launchBrowser,
  markAccountUnusable,
  removeAccountFromGroup,
  stopBrowser,
} from '@/api'
import { uploadToCliproxy } from '@/api/cliproxy'
import type { AutomationOperationDefinition } from '@/features/automation/operationMeta'
import { createDefaultBrowserProfile } from '@/features/browser/browserProfileDefaults'
import type { RemoteDesktopTarget } from '@/features/browser/components/RemoteDesktopModal'
import { mapOpKeyToResumeAction } from '@/features/browser/remoteDesktop'
import {
  areNumberRecordsEqual,
  areNumberSetsEqual,
  buildBrowserRuntimeState,
  updateLoadingAccountSet,
  updateRunningAccountSet,
} from '@/features/browser/runtime'
import { useBrowserStatusSync } from '@/features/browser/useBrowserStatusSync'
import {
  useAutomation,
  useAutomationEvents,
  useAutomationOpStates,
} from '@/contexts/automationContext'
import type { Account, Group } from '@/types'
import { shouldClearOpStateOnBrowserStop } from '@/types/automation'
import { getErrorMessage, isBrowserPoolBusyError } from '@/utils/http'
import { generateTOTP } from '@/utils/totp'

import { useSwapOperation } from './useSwapOperation'
import {
  FAMILY_GROUP_CAPACITY,
  FAMILY_GROUP_MAX_SUB_MEMBERS,
  compareEmail,
  getGroupMemberOptions,
  getSortedGroupAccounts,
  parseEmailInput,
} from './utils'

export function useGroupDetailController(groupId: number) {
  const { message: msg, modal } = App.useApp()

  const [group, setGroup] = useState<Group | null>(null)
  const [loading, setLoading] = useState(false)
  const [masked, setMasked] = useState(false)
  const [browserRunning, setBrowserRunning] = useState<Set<number>>(new Set())
  const [browserLoading, setBrowserLoading] = useState<Set<number>>(new Set())
  const [profileMap, setProfileMap] = useState<Record<number, number>>({})
  const [activeOp, setActiveOp] = useState<AutomationOperationDefinition | null>(null)
  const [activeAccountId, setActiveAccountId] = useState<number | null>(null)
  const [paymentAccountId, setPaymentAccountId] = useState<number | null>(null)
  const [remoteDesktopTarget, setRemoteDesktopTarget] = useState<RemoteDesktopTarget | null>(null)
  const [formValues, setFormValues] = useState<Record<string, string>>({})
  const [selectedEmails, setSelectedEmails] = useState<string[]>([])
  const [selectedAccountId, setSelectedAccountId] = useState<number | null>(null)
  const [availableAccountOptions, setAvailableAccountOptions] = useState<{ label: string; value: string }[]>([])
  const [availableAccountsLoading, setAvailableAccountsLoading] = useState(false)
  const availableSearchTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const prevBrowserRunningRef = useRef<Set<number>>(new Set())

  const { execute, cancel, setOpState, resetOpState, clearOpState } = useAutomation()
  const opStates = useAutomationOpStates()
  const opStatesRef = useRef(opStates)

  useEffect(() => {
    opStatesRef.current = opStates
  }, [opStates])

  const loadGroup = useCallback(async () => {
    setLoading(true)
    try {
      const { data } = await getGroup(groupId)
      setGroup(data)
    } catch {
      msg.error('加载分组详情失败')
    } finally {
      setLoading(false)
    }
  }, [groupId, msg])

  const loadBrowserStatus = useCallback(async () => {
    try {
      const { data } = await getBrowserProfiles()
      const runtimeState = buildBrowserRuntimeState(data.profiles)
      const prevRunning = prevBrowserRunningRef.current
      for (const accountId of prevRunning) {
        if (!runtimeState.runningAccountIds.has(accountId)) {
          if (shouldClearOpStateOnBrowserStop(opStatesRef.current[accountId])) {
            clearOpState(accountId)
          }
          setRemoteDesktopTarget((previous) => (previous?.accountId === accountId ? null : previous))
        }
      }
      prevBrowserRunningRef.current = new Set(runtimeState.runningAccountIds)
      setProfileMap((prev) =>
        areNumberRecordsEqual(prev, runtimeState.profileMap) ? prev : runtimeState.profileMap,
      )
      setBrowserRunning((prev) =>
        areNumberSetsEqual(prev, runtimeState.runningAccountIds) ? prev : runtimeState.runningAccountIds,
      )
    } catch {
      // noop
    }
  }, [clearOpState])

  useEffect(() => {
    void loadGroup()
    void loadBrowserStatus()
  }, [loadBrowserStatus, loadGroup])

  useBrowserStatusSync(loadBrowserStatus, browserRunning.size > 0)

  // 清理防抖 timer
  useEffect(() => {
    return () => {
      if (availableSearchTimer.current) {
        clearTimeout(availableSearchTimer.current)
      }
    }
  }, [])

  // 任务结束后同步本分组数据与浏览器真实运行态（Provider 内已经弹了全局 message，这里只做本页副作用）
  useAutomationEvents({
    onSuccess: (_opKey, _message, accountId) => {
      if (group?.accounts?.some((account) => account.id === accountId)) {
        void loadGroup()
      }
      void loadBrowserStatus()
    },
    onFail: () => {
      void loadBrowserStatus()
    },
    onError: () => {
      void loadBrowserStatus()
    },
  })

  const executeViaWs = useCallback(
    (accountId: number, action: string, extra: Record<string, string> = {}, opKey?: string) => {
      setSelectedAccountId(accountId)
      execute(accountId, action, extra, opKey)
    },
    [execute],
  )

  const toggleBrowserLoading = useCallback((accountId: number, loadingState: boolean) => {
    setBrowserLoading((previous) => updateLoadingAccountSet(previous, accountId, loadingState))
  }, [])

  const handleLaunchBrowser = useCallback(async (accountId: number) => {
    setSelectedAccountId(accountId)
    toggleBrowserLoading(accountId, true)

    try {
      let profileId = profileMap[accountId]
      if (!profileId) {
        const account = (group?.accounts ?? []).find((item) => item.id === accountId)
        const result = await createBrowserProfile(
          createDefaultBrowserProfile(accountId, account?.email ?? ''),
        )
        profileId = result.data.id
        setProfileMap((previous) => ({ ...previous, [accountId]: profileId }))
      }

      await launchBrowser(profileId)
      prevBrowserRunningRef.current.add(accountId)
      setBrowserRunning((previous) => updateRunningAccountSet(previous, accountId, true))
      void loadBrowserStatus()
      msg.success('浏览器已启动，开始自动登录...')
      executeViaWs(accountId, 'login', {}, 'login')
    } catch (error: unknown) {
      if (isBrowserPoolBusyError(error)) {
        msg.warning({
          content: getErrorMessage(error, '浏览器并发已满或内存不足，请稍候重试'),
          duration: 6,
        })
      } else {
        msg.error(getErrorMessage(error, '启动失败'))
      }
      void loadBrowserStatus()
    } finally {
      toggleBrowserLoading(accountId, false)
    }
  }, [executeViaWs, group?.accounts, loadBrowserStatus, msg, profileMap, toggleBrowserLoading])

  const handleStopBrowser = useCallback(async (accountId: number) => {
    const profileId = profileMap[accountId]
    if (!profileId) {
      return
    }

    toggleBrowserLoading(accountId, true)
    try {
      await stopBrowser(profileId)
      prevBrowserRunningRef.current.delete(accountId)
      setBrowserRunning((previous) => updateRunningAccountSet(previous, accountId, false))
      if (shouldClearOpStateOnBrowserStop(opStatesRef.current[accountId])) {
        clearOpState(accountId)
      }
      setRemoteDesktopTarget((previous) => (previous?.accountId === accountId ? null : previous))
      msg.success('浏览器已停止')
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '停止失败'))
      void loadBrowserStatus()
    } finally {
      toggleBrowserLoading(accountId, false)
    }
  }, [clearOpState, loadBrowserStatus, msg, profileMap, toggleBrowserLoading])

  const handleToggleBrowser = useCallback((accountId: number, running: boolean) => {
    if (running) {
      if (opStatesRef.current[accountId]?.runningOpKey) {
        cancel(accountId)
      }
      void handleStopBrowser(accountId)
      return
    }

    void handleLaunchBrowser(accountId)
  }, [cancel, handleLaunchBrowser, handleStopBrowser])

  const handleCancelOperation = useCallback((accountId: number) => {
    cancel(accountId)
    msg.info('已请求取消任务')
  }, [cancel, msg])

  const handleDiscover = useCallback(async (accountId: number) => {
    resetOpState(accountId, 'family-discover')

    try {
      const { data } = await discoverFamily(accountId)
      if (data.success) {
        msg.success(data.message || '同步成功')
        await loadGroup()
      } else if (data.cookies_expired) {
        msg.warning(data.message || 'Cookies 已过期，请重新登录')
      } else {
        msg.warning(data.message || '同步失败')
      }
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '同步请求失败'))
    } finally {
      setOpState(accountId, { runningOpKey: null, cancelling: false })
    }
  }, [loadGroup, msg, resetOpState, setOpState])

  const loadAvailableAccounts = useCallback(async (search: string = '') => {
    setAvailableAccountsLoading(true)
    try {
      const { data } = await getAvailableAccounts(search)
      setAvailableAccountOptions(
        data.accounts
          .map((a) => ({ label: a.email, value: a.email }))
          .sort((left, right) => compareEmail(left.label, right.label)),
      )
    } catch {
      // noop
    } finally {
      setAvailableAccountsLoading(false)
    }
  }, [])

  const handleAvailableAccountSearch = useCallback((value: string) => {
    if (availableSearchTimer.current) {
      clearTimeout(availableSearchTimer.current)
    }
    availableSearchTimer.current = setTimeout(() => {
      void loadAvailableAccounts(value)
    }, 300)
  }, [loadAvailableAccounts])

  const memberOptions = useMemo(
    () => getGroupMemberOptions(group, activeAccountId),
    [activeAccountId, group],
  )

  const swap = useSwapOperation({
    executeViaWs,
    memberOptions,
    msg,
  })

  const openOperationModal = useCallback((accountId: number, operation: AutomationOperationDefinition) => {
    setFormValues({})
    setSelectedEmails([])
    swap.resetSwapState()
    setActiveOp(operation)
    setActiveAccountId(accountId)
    // 打开邀请或换号弹窗时预加载可用账号
    if (operation.key === 'family-invite' || operation.key === 'family-swap') {
      void loadAvailableAccounts()
    }
  }, [loadAvailableAccounts, swap])

  const handleOperationClick = useCallback((accountId: number, operation: AutomationOperationDefinition) => {
    if (operation.key === 'family-discover') {
      void handleDiscover(accountId)
      return
    }

    if (operation.needBrowser && !browserRunning.has(accountId)) {
      msg.warning('请先启动浏览器')
      return
    }

    if (operation.key === 'payments-country') {
      setPaymentAccountId(accountId)
      return
    }

    if (operation.key === 'payments-close-profile') {
      modal.confirm({
        title: '关闭 Google 支付资料',
        content: React.createElement(
          'div',
          { style: { lineHeight: 1.7, fontSize: 13 } },
          React.createElement(
            'p',
            { style: { marginBottom: 6 } },
            '将仅关闭当前账号的 Google Payments 支付资料，不会绑卡、填写银行卡信息或新增付款方式。',
          ),
          React.createElement(
            'p',
            { style: { marginBottom: 6 } },
            '如果账号仅有 Google Ads 处于活跃状态，会先按现有流程撤销 Google Ads，再关闭支付资料。',
          ),
          React.createElement(
            'p',
            { style: { marginBottom: 0 } },
            '关闭后不可恢复；若存在其他有效订阅或未决问题，Google 可能阻止关闭，需要人工处理。',
          ),
        ),
        okText: '确认关闭支付资料',
        okButtonProps: { danger: true },
        cancelText: '取消',
        onOk: () => {
          executeViaWs(accountId, 'payments-close-profile', {}, 'payments-close-profile')
        },
      })
      return
    }

    // 换号走弹窗
    if (operation.key === 'family-swap') {
      openOperationModal(accountId, operation)
      return
    }

    if (!operation.fields) {
      executeViaWs(accountId, operation.key, {}, operation.key)
      return
    }

    openOperationModal(accountId, operation)
  }, [browserRunning, executeViaWs, handleDiscover, modal, msg, openOperationModal])

  const handleClosePaymentsCountry = useCallback(() => {
    setPaymentAccountId(null)
  }, [])

  const handleExecutePaymentsCountry = useCallback((accountId: number) => {
    executeViaWs(accountId, 'payments-country', {}, 'payments-country')
  }, [executeViaWs])

  const handleOpenRemoteDesktop = useCallback(
    (account?: Account | null, hint?: string) => {
      if (account) {
        const accountOp = opStates[account.id]
        const extraAction =
          typeof accountOp?.resultExtra?.resume_action === 'string'
            ? mapOpKeyToResumeAction(accountOp.resultExtra.resume_action)
            : undefined
        const inferredAction = extraAction ?? mapOpKeyToResumeAction(accountOp?.lastOpKey)
        setRemoteDesktopTarget({
          accountId: account.id,
          profileId: profileMap[account.id] ?? null,
          email: account.email,
          hint: hint ?? null,
          resumeAction: inferredAction,
        })
        return
      }
      setRemoteDesktopTarget({
        accountId: null,
        profileId: null,
        email: null,
        hint: hint ?? null,
      })
    },
    [opStates, profileMap],
  )

  const handleCloseRemoteDesktop = useCallback(() => {
    setRemoteDesktopTarget(null)
  }, [])

  const handleResumeLogin = useCallback(
    (accountId: number, target?: RemoteDesktopTarget) => {
      if (!browserRunning.has(accountId)) {
        void handleLaunchBrowser(accountId)
        return
      }
      const accountOp = opStates[accountId]
      const extraAction =
        typeof accountOp?.resultExtra?.resume_action === 'string'
          ? mapOpKeyToResumeAction(accountOp.resultExtra.resume_action)
          : undefined
      const action =
        target?.resumeAction ?? extraAction ?? mapOpKeyToResumeAction(accountOp?.lastOpKey) ?? 'login'

      if (action === 'payments-close-profile') {
        msg.info('正在继续关闭支付资料，请稍候...')
        executeViaWs(accountId, 'payments-close-profile', {}, 'payments-close-profile')
        return
      }
      if (action === 'payments-country') {
        msg.info('正在继续改美区，请稍候...')
        executeViaWs(accountId, 'payments-country', {}, 'payments-country')
        return
      }
      if (action === 'oauth') {
        msg.info('正在继续 OAuth 授权，请稍候...')
        executeViaWs(accountId, 'oauth', {}, 'oauth')
        return
      }
      if (action === 'password-change') {
        msg.info('正在继续修改密码，请稍候...')
        executeViaWs(accountId, 'change-password', {}, 'change-password')
        return
      }
      if (action === 'rebind-2fa') {
        msg.info('正在继续换绑 2FA，请稍候...')
        executeViaWs(accountId, 'rebind-2fa', {}, 'rebind-2fa')
        return
      }
      if (action === 'signout-others') {
        msg.info('正在继续登出其他设备，请稍候...')
        executeViaWs(accountId, 'signout-others', {}, 'signout-others')
        return
      }
      msg.info('正在继续登录，请稍候...')
      executeViaWs(accountId, 'login', {}, 'login')
    },
    [browserRunning, executeViaWs, handleLaunchBrowser, msg, opStates],
  )

  const handlePhoneVerify = useCallback((accountId: number, validationUrl: string) => {
    if (!browserRunning.has(accountId)) {
      msg.warning('请先启动浏览器')
      return
    }

    executeViaWs(accountId, 'phone-verify', { validation_url: validationUrl }, 'phone-verify')
  }, [browserRunning, executeViaWs, msg])

  const handleFieldModalOk = useCallback(() => {
    if (!activeOp || activeAccountId === null) {
      return
    }

    if (activeOp.key === 'family-invite') {
      if (selectedEmails.length === 0) {
        msg.warning('请输入至少一个邮箱')
        return
      }
      executeViaWs(activeAccountId, 'family-batch-invite', { invite_emails: selectedEmails.join(',') }, 'family-invite')
    } else if (activeOp.key === 'family-remove') {
      if (selectedEmails.length === 0) {
        msg.warning('请选择至少一个成员')
        return
      }
      executeViaWs(activeAccountId, 'family-batch-remove', { member_emails: selectedEmails.join(',') }, 'family-remove')
    } else if (activeOp.key === 'family-swap') {
      if (!swap.executeSwap(activeAccountId, selectedEmails)) {
        return
      }
    } else {
      for (const field of activeOp.fields ?? []) {
        if (!formValues[field.name]?.trim()) {
          msg.warning(`请输入${field.placeholder}`)
          return
        }
      }

      const extra = Object.fromEntries(
        (activeOp.fields ?? []).map((field) => [field.name, formValues[field.name].trim()]),
      )
      executeViaWs(activeAccountId, activeOp.key, extra, activeOp.key)
    }

    setActiveOp(null)
    setActiveAccountId(null)
  }, [activeAccountId, activeOp, executeViaWs, formValues, msg, selectedEmails, swap])

  const handleEmailSearch = useCallback((value: string) => {
    const emails = parseEmailInput(value)
    if (emails.length === 0) {
      return
    }

    setSelectedEmails((previous) => Array.from(new Set([...previous, ...emails])))
  }, [])

  const copyToClipboard = useCallback((text: string, label: string) => {
    void navigator.clipboard.writeText(text).then(() => {
      msg.success(`${label}已复制`)
    })
  }, [msg])

  const copyTOTPCode = useCallback((secret: string) => {
    try {
      const { code } = generateTOTP(secret)
      void navigator.clipboard.writeText(code).then(() => {
        msg.success(`2FA 验证码已复制: ${code}`)
      })
    } catch {
      msg.error('生成验证码失败')
    }
  }, [msg])

  const handleOAuth = useCallback((accountId: number) => {
    if (!browserRunning.has(accountId)) {
      msg.warning('请先启动浏览器')
      return
    }

    executeViaWs(accountId, 'oauth', {}, 'oauth')
  }, [browserRunning, executeViaWs, msg])

  const handleCopyOAuthJson = useCallback(async (accountId: number) => {
    try {
      const { data } = await getOAuthCredential(accountId)
      await navigator.clipboard.writeText(JSON.stringify(data, null, 2))
      msg.success('OAuth JSON 已复制到剪贴板')
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '获取 OAuth 凭证失败'))
    }
  }, [msg])

  const handleDownloadOAuth = useCallback(async (accountId: number) => {
    try {
      const { blob, filename } = await downloadOAuthCredential(accountId)
      const link = document.createElement('a')
      link.href = URL.createObjectURL(blob)
      link.download = filename
      link.click()
      URL.revokeObjectURL(link.href)
      msg.success('下载成功')
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '下载失败'))
    }
  }, [msg])

  const handleRemoveFromGroup = useCallback(async (accountId: number) => {
    try {
      await removeAccountFromGroup(accountId)
      msg.success('账号已从分组移除')
      await loadGroup()
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '移除失败'))
    }
  }, [loadGroup, msg])

  const handleMarkUnusable = useCallback(async (accountId: number) => {
    try {
      await markAccountUnusable(accountId)
      msg.success('已标记为无法使用')
      await loadGroup()
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '标记失败'))
    }
  }, [loadGroup, msg])

  const handleClearStatus = useCallback(async (accountId: number) => {
    try {
      await clearAccountStatus(accountId)
      msg.success('已恢复正常状态')
      await loadGroup()
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '操作失败'))
    }
  }, [loadGroup, msg])

  const sortedAccounts = useMemo(() => getSortedGroupAccounts(group), [group])

  const [batchRunning, setBatchRunning] = useState<string | null>(null)

  const [selectedForUpload, setSelectedForUpload] = useState<Set<number>>(new Set())
  const [uploadingToCliproxy, setUploadingToCliproxy] = useState(false)

  const mainAccountId = group?.main_account_id ?? null

  const handleBatchLaunch = useCallback(async () => {
    const targets = sortedAccounts.filter(
      (a) => a.id !== mainAccountId && !browserRunning.has(a.id),
    )
    if (targets.length === 0) {
      msg.info('所有子号浏览器已启动')
      return
    }
    setBatchRunning('launch')
    try {
      await Promise.allSettled(targets.map((account) => handleLaunchBrowser(account.id)))
    } finally {
      setBatchRunning(null)
    }
  }, [browserRunning, handleLaunchBrowser, mainAccountId, msg, sortedAccounts])

  const handleBatchStop = useCallback(async () => {
    const targets = sortedAccounts.filter(
      (a) => a.id !== mainAccountId && browserRunning.has(a.id),
    )
    if (targets.length === 0) {
      msg.info('没有运行中的子号浏览器')
      return
    }
    setBatchRunning('stop')
    try {
      await Promise.allSettled(
        targets.map(async (account) => {
          if (opStatesRef.current[account.id]?.runningOpKey) {
            cancel(account.id)
          }
          await handleStopBrowser(account.id)
        }),
      )
    } finally {
      setBatchRunning(null)
    }
  }, [browserRunning, cancel, handleStopBrowser, mainAccountId, msg, sortedAccounts])

  const handleBatchOAuth = useCallback(() => {
    const targets = sortedAccounts.filter(
      (a) => a.id !== mainAccountId && browserRunning.has(a.id),
    )
    if (targets.length === 0) {
      msg.warning('请先启动子号浏览器')
      return
    }
    for (const account of targets) {
      handleOAuth(account.id)
    }
  }, [browserRunning, handleOAuth, mainAccountId, msg, sortedAccounts])

  const handleBatchAccept = useCallback(() => {
    const targets = sortedAccounts.filter(
      (a) => a.id !== mainAccountId && a.is_family_pending === true,
    )
    if (targets.length === 0) {
      msg.info('没有待接受的邀请')
      return
    }
    for (const account of targets) {
      execute(account.id, 'family-accept', {}, 'family-accept')
    }
  }, [execute, mainAccountId, msg, sortedAccounts])

  useEffect(() => {
    if (!group?.accounts) return
    const valid = new Set(group.accounts.map((a) => a.id))
    setSelectedForUpload((prev) => {
      const next = new Set(Array.from(prev).filter((id) => valid.has(id)))
      return next.size === prev.size ? prev : next
    })
  }, [group?.accounts])

  const handleToggleUploadSelect = useCallback((id: number) => {
    setSelectedForUpload((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  const handleSelectAllUploadable = useCallback(() => {
    const mainId = group?.main_account_id ?? null
    const ids = (group?.accounts ?? [])
      .filter((a) => a.has_oauth_credential && a.id !== mainId)
      .map((a) => a.id)
    setSelectedForUpload(new Set(ids))
  }, [group?.accounts, group?.main_account_id])

  const handleClearUploadSelection = useCallback(() => {
    setSelectedForUpload(new Set())
  }, [])

  const handleUploadToCliproxy = useCallback(async () => {
    const ids = Array.from(selectedForUpload)
    if (ids.length === 0) return
    setUploadingToCliproxy(true)
    try {
      const { data } = await uploadToCliproxy(ids)
      const lines = data.items.map(
        (item) => `${item.success ? '✓' : '✗'} ${item.email} — ${item.message}`,
      )
      if (data.failed === 0) {
        msg.success(`全部上传成功 (${data.succeeded}/${data.total})`)
        setSelectedForUpload(new Set())
      } else {
        msg.warning(`${data.succeeded} 成功, ${data.failed} 失败`)
      }
      Modal.info({
        title: `上传结果 (${data.succeeded}/${data.total})`,
        width: 520,
        content: React.createElement(
          'div',
          { style: { maxHeight: 300, overflowY: 'auto' } },
          ...lines.map((line, i) =>
            React.createElement('div', {
              key: i,
              style: { fontFamily: 'monospace', fontSize: 12, padding: '2px 0' },
              children: line,
            }),
          ),
        ),
      })
    } catch (error: unknown) {
      msg.error(getErrorMessage(error, '上传失败'))
    } finally {
      setUploadingToCliproxy(false)
    }
  }, [msg, selectedForUpload])

  const handleSelectAllMembers = useCallback(() => {
    setSelectedEmails(swap.handleSelectAllMembers())
  }, [swap])

  const handleClearSelectedEmails = useCallback(() => {
    setSelectedEmails([])
  }, [])

  const inviteCapacityLeft = useMemo(() => {
    const currentCount = group?.accounts?.length ?? 0
    return Math.max(0, FAMILY_GROUP_CAPACITY - currentCount)
  }, [group?.accounts])

  const swapNewCapacityLeft = useMemo(() => {
    const currentCount = group?.accounts?.length ?? 0
    const afterRemoval = currentCount - selectedEmails.length
    return Math.max(0, Math.min(FAMILY_GROUP_MAX_SUB_MEMBERS, FAMILY_GROUP_CAPACITY - afterRemoval))
  }, [group?.accounts, selectedEmails.length])

  const handleSelectAllInviteEmails = useCallback(() => {
    const limit = Math.min(inviteCapacityLeft, availableAccountOptions.length)
    if (limit <= 0) {
      msg.warning('家庭组已满（上限 6 人）')
      return
    }
    setSelectedEmails(availableAccountOptions.slice(0, limit).map((option) => option.value))
  }, [availableAccountOptions, inviteCapacityLeft, msg])

  const handleSelectAllSwapManualEmails = useCallback(() => {
    const limit = Math.min(swapNewCapacityLeft, availableAccountOptions.length)
    if (limit <= 0) {
      msg.warning('已达到家庭组上限，请先增加要移除的成员')
      return
    }
    swap.setSwapManualEmails(availableAccountOptions.slice(0, limit).map((option) => option.value))
  }, [availableAccountOptions, msg, swap, swapNewCapacityLeft])

  const handleClearSwapManualEmails = useCallback(() => {
    swap.setSwapManualEmails([])
  }, [swap])
  const selectedAccount = useMemo(
    () => (group?.accounts ?? []).find((account) => account.id === selectedAccountId) ?? null,
    [group?.accounts, selectedAccountId],
  )
  const paymentAccount = useMemo(
    () => (group?.accounts ?? []).find((account) => account.id === paymentAccountId) ?? null,
    [group?.accounts, paymentAccountId],
  )
  const selectedOpState = selectedAccountId !== null ? (opStates[selectedAccountId] ?? null) : null

  // 页面刷新恢复后台任务时，若尚未手动选中账号，自动聚焦正在执行或有最新日志的账号。
  useEffect(() => {
    if (selectedAccountId !== null || !group?.accounts?.length) {
      return
    }
    const running = group.accounts.find((account) => Boolean(opStates[account.id]?.runningOpKey))
    if (running) {
      setSelectedAccountId(running.id)
      return
    }
    const withRecentLog = group.accounts.find((account) => Boolean(opStates[account.id]))
    if (withRecentLog) {
      setSelectedAccountId(withRecentLog.id)
    }
  }, [group?.accounts, opStates, selectedAccountId])

  return {
    activeOp,
    availableAccountOptions,
    availableAccountsLoading,
    batchRunning,
    browserLoading,
    browserRunning,
    formValues,
    group,
    handleAvailableAccountSearch,
    handleBatchAccept,
    handleBatchLaunch,
    handleBatchOAuth,
    handleBatchStop,
    handleCancelOperation,
    handleClearSelectedEmails,
    handleClearStatus,
    handleClearSwapManualEmails,
    handleClearUploadSelection,
    handleCloseRemoteDesktop,
    handleCopyOAuthJson,
    handleDownloadOAuth,
    handleEmailSearch,
    handleClosePaymentsCountry,
    handleExecutePaymentsCountry,
    handleFieldModalOk,
    handleMarkUnusable,
    handleOAuth,
    handleOpenRemoteDesktop,
    handleOperationClick,
    handlePhoneVerify,
    handleRemoveFromGroup,
    handleResumeLogin,
    handleSelectAllInviteEmails,
    handleSelectAllMembers,
    handleSelectAllSwapManualEmails,
    handleSelectAllUploadable,
    handleToggleBrowser,
    handleToggleUploadSelect,
    handleUploadToCliproxy,
    inviteCapacityLeft,
    swapNewCapacityLeft,
    loadGroup,
    loading,
    masked,
    memberOptions,
    paymentAccount,
    profileMap,
    remoteDesktopTarget,
    selectedAccount,
    selectedAccountId,
    selectedEmails,
    selectedForUpload,
    selectedOpState,
    setActiveAccountId,
    setActiveOp,
    setFormValues,
    setMasked,
    setSelectedAccountId,
    setSelectedEmails,
    setSwapManualEmails: swap.setSwapManualEmails,
    sortedAccounts,
    swapManualEmails: swap.swapManualEmails,
    uploadingToCliproxy,
    copyToClipboard,
    copyTOTPCode,
  }
}
