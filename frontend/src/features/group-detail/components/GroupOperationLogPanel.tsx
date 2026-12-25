import { Button, Flex, Space, Tag, Tooltip, Typography } from 'antd'
import { theme as antTheme } from 'antd'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  DesktopOutlined,
  ExclamationCircleOutlined,
  GoogleOutlined,
  LoadingOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  StopOutlined,
} from '@ant-design/icons'
import { useEffect, useState } from 'react'

import { getAccountBrowserPageState, type BrowserPageState } from '@/api/browser'
import { getOperationLabel } from '@/features/automation/opProgress'
import {
  getPageStateStageTone,
  mapOpKeyToResumeAction,
  resolveEffectiveResumeAction,
  resolveShortResumeLabel,
  type RemoteDesktopTarget,
} from '@/features/browser/remoteDesktop'
import type { Account } from '@/types'
import {
  formatAutomationErrorBadge,
  isAccountOpCancelled,
  isAccountOpCancelling,
  isAccountOpQueued,
  needsManualDesktopIntervention,
  type AccountOpState,
} from '@/types/automation'

const { Text } = Typography

const LOG_PANEL_PAGE_POLL_MS = 3000

interface GroupOperationLogPanelProps {
  account: Account | null
  opState: AccountOpState | null
  isBrowserRunning?: boolean
  onOpenRemoteDesktop?: (account: Account, hint?: string) => void
  onResumeLogin?: (accountId: number, target?: RemoteDesktopTarget) => void
  onCancelOperation?: (accountId: number) => void
}

export function GroupOperationLogPanel({
  account,
  opState,
  isBrowserRunning = false,
  onOpenRemoteDesktop,
  onResumeLogin,
  onCancelOperation,
}: GroupOperationLogPanelProps) {
  const { token } = antTheme.useToken()
  const [pageStateEntry, setPageStateEntry] = useState<{
    accountId: number
    state: BrowserPageState
  } | null>(null)

  const accountId = account?.id ?? null

  useEffect(() => {
    if (!accountId || !isBrowserRunning) {
      return
    }

    let active = true
    let inFlight = false

    const poll = async () => {
      if (!active || inFlight) return
      if (typeof document !== 'undefined' && document.hidden) return
      inFlight = true
      try {
        const { data } = await getAccountBrowserPageState(accountId)
        if (!active) return
        setPageStateEntry({ accountId, state: data })
      } catch {
        // 轮询失败静默忽略，不干扰日志展示
      } finally {
        inFlight = false
      }
    }

    void poll()
    const timer = window.setInterval(() => {
      void poll()
    }, LOG_PANEL_PAGE_POLL_MS)

    const handleVisibility = () => {
      if (!document.hidden) {
        void poll()
      }
    }
    document.addEventListener('visibilitychange', handleVisibility)

    return () => {
      active = false
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', handleVisibility)
      setPageStateEntry(null)
    }
  }, [accountId, isBrowserRunning])

  const livePageState =
    accountId !== null && isBrowserRunning && pageStateEntry?.accountId === accountId
      ? pageStateEntry.state
      : null
  const stageTone = getPageStateStageTone(livePageState)
  const stageTagColor =
    stageTone === 'warning'
      ? 'orange'
      : stageTone === 'success'
        ? 'green'
        : stageTone === 'processing'
          ? 'blue'
          : 'default'

  const needsManual = needsManualDesktopIntervention(opState)
  const isQueued = isAccountOpQueued(opState)
  const isCancelling = isAccountOpCancelling(opState)
  const isCancelled = isAccountOpCancelled(opState)
  const errorBadge = formatAutomationErrorBadge(opState?.resultErrorCode)
  const currentUrl =
    typeof opState?.resultExtra?.current_url === 'string'
      ? opState.resultExtra.current_url
      : ''
  const extraResumeAction =
    typeof opState?.resultExtra?.resume_action === 'string'
      ? mapOpKeyToResumeAction(opState.resultExtra.resume_action)
      : undefined
  const inferredOpAction = extraResumeAction ?? mapOpKeyToResumeAction(opState?.lastOpKey)
  const effectiveResumeAction = resolveEffectiveResumeAction(
    account
      ? {
          accountId: account.id,
          email: account.email,
          resumeAction: inferredOpAction,
        }
      : null,
    livePageState,
  )
  const shortResumeLabel = resolveShortResumeLabel(
    effectiveResumeAction,
    needsManual || Boolean(livePageState?.can_auto_resume),
  )

  const showFailureActions =
    Boolean(account) &&
    Boolean(opState) &&
    !opState?.runningOpKey &&
    opState?.resultSuccess === false &&
    !isCancelled &&
    isBrowserRunning
  const showResumeLoginAction =
    Boolean(onResumeLogin) &&
    isBrowserRunning &&
    (needsManual ||
      opState?.lastOpKey === 'login' ||
      opState?.lastOpKey === 'payments-country' ||
      opState?.lastOpKey === 'payments-close-profile' ||
      opState?.lastOpKey === 'oauth' ||
      opState?.lastOpKey === 'rebind-2fa' ||
      opState?.lastOpKey === 'signout-others' ||
      opState?.resultErrorCode === 'cookies_expired')
  const showLiveQuickResume =
    Boolean(account) &&
    Boolean(onResumeLogin) &&
    !opState?.runningOpKey &&
    Boolean(livePageState?.running) &&
    Boolean(livePageState?.can_auto_resume) &&
    livePageState?.stage !== 'blank' &&
    !showFailureActions

  return (
    <div
      style={{
        flex: 1,
        display: 'flex',
        flexDirection: 'column',
        border: `1px solid ${token.colorBorderSecondary}`,
        borderRadius: 8,
        background: token.colorBgContainer,
        minHeight: 0,
      }}
    >
      <div style={{ padding: '8px 12px', borderBottom: `1px solid ${token.colorBorderSecondary}`, flexShrink: 0 }}>
        {account ? (
          <Flex align="center" justify="space-between" gap={8}>
            <Flex align="center" gap={6} style={{ minWidth: 0 }}>
              <GoogleOutlined style={{ color: '#4285f4', fontSize: 14, flexShrink: 0 }} />
              <Text strong ellipsis style={{ fontSize: 13 }}>{account.email}</Text>
              {opState?.runningOpKey ? (
                <Tag color="processing" style={{ margin: 0 }}>{getOperationLabel(opState.runningOpKey)}</Tag>
              ) : null}
              {isCancelling ? (
                <Tag color="default" icon={<LoadingOutlined />} style={{ margin: 0 }}>
                  取消中
                </Tag>
              ) : isQueued ? (
                <Tag color="gold" icon={<ClockCircleOutlined />} style={{ margin: 0 }}>
                  排队中
                </Tag>
              ) : null}
            </Flex>
            <Flex align="center" gap={6} style={{ flexShrink: 0 }}>
              {opState?.runningOpKey && onCancelOperation ? (
                <Button
                  size="small"
                  danger
                  icon={<StopOutlined />}
                  loading={Boolean(opState.cancelling)}
                  disabled={Boolean(opState.cancelling)}
                  onClick={() => onCancelOperation(account.id)}
                >
                  {opState.cancelling ? '正在取消...' : isQueued ? '取消排队' : '取消任务'}
                </Button>
              ) : null}
              {isBrowserRunning && onOpenRemoteDesktop ? (
                <Tooltip title="打开容器远程桌面查看或手动操作浏览器">
                  <Button
                    size="small"
                    icon={<DesktopOutlined />}
                    onClick={() => onOpenRemoteDesktop(account)}
                  >
                    远程桌面
                  </Button>
                </Tooltip>
              ) : null}
            </Flex>
          </Flex>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>点击左侧卡片查看日志</Text>
        )}
      </div>

      {account && livePageState?.running ? (
        <div
          style={{
            padding: '6px 12px',
            borderBottom: `1px solid ${token.colorBorderSecondary}`,
            background:
              stageTone === 'warning'
                ? token.colorWarningBg
                : stageTone === 'success'
                  ? token.colorSuccessBg
                  : token.colorFillAlter,
            flexShrink: 0,
          }}
        >
          <Flex align="center" justify="space-between" gap={8} wrap>
            <Flex align="center" gap={6} wrap style={{ minWidth: 0, flex: 1 }}>
              <Tag color="geekblue" icon={<RadarChartOutlined />} style={{ margin: 0 }}>
                {livePageState.flow_label}
              </Tag>
              <Tag
                color={stageTagColor}
                icon={
                  stageTone === 'warning' ? (
                    <ExclamationCircleOutlined />
                  ) : stageTone === 'success' ? (
                    <CheckCircleOutlined />
                  ) : undefined
                }
                style={{ margin: 0 }}
              >
                {livePageState.stage_label}
              </Tag>
              {livePageState.active_url ? (
                <Tooltip title={livePageState.summary}>
                  <Text
                    type="secondary"
                    ellipsis
                    style={{
                      fontSize: 11,
                      fontFamily: "'SF Mono', Consolas, monospace",
                      maxWidth: 260,
                    }}
                  >
                    {livePageState.active_url}
                  </Text>
                </Tooltip>
              ) : null}
            </Flex>
            {showLiveQuickResume && onResumeLogin ? (
              <Button
                size="small"
                type="primary"
                icon={<PlayCircleOutlined />}
                onClick={() =>
                  onResumeLogin(account.id, {
                    accountId: account.id,
                    email: account.email,
                    resumeAction: effectiveResumeAction,
                  })
                }
              >
                {shortResumeLabel}
              </Button>
            ) : null}
          </Flex>
        </div>
      ) : null}

      <div
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: '8px 12px',
          fontFamily: "'SF Mono', Consolas, monospace",
          fontSize: 12,
          lineHeight: '20px',
        }}
      >
        {opState ? (
          <>
            {opState.steps.length === 0 && opState.runningOpKey ? (
              <Flex align="center" gap={6}>
                {isCancelling ? (
                  <LoadingOutlined style={{ color: token.colorTextSecondary, fontSize: 12 }} />
                ) : isQueued ? (
                  <ClockCircleOutlined style={{ color: '#faad14', fontSize: 12 }} />
                ) : (
                  <LoadingOutlined style={{ color: '#1677ff', fontSize: 12 }} />
                )}
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {isCancelling ? '正在取消...' : isQueued ? '排队等待空闲浏览器槽位...' : '等待执行...'}
                </Text>
              </Flex>
            ) : null}

            {opState.steps.map((step, index) => (
              <div key={`${step.name}-${index}`} style={{ marginBottom: 2 }}>
                <span
                  style={{
                    color:
                      step.status === 'fail'
                        ? '#ff4d4f'
                        : step.status === 'ok'
                          ? '#52c41a'
                          : step.status === 'skip'
                            ? '#faad14'
                            : token.colorText,
                    fontWeight: 500,
                  }}
                >
                  {step.name}
                </span>
                {step.message ? (
                  /^https?:\/\//.test(step.message) ? (
                    <a
                      href={step.message}
                      target="_blank"
                      rel="noopener noreferrer"
                      style={{ marginLeft: 8, fontSize: 11, color: '#1677ff', wordBreak: 'break-all' }}
                      title={step.message}
                    >
                      {step.message.length > 60 ? `${step.message.slice(0, 60)}...` : step.message}
                    </a>
                  ) : (
                    <span style={{ color: token.colorTextTertiary, marginLeft: 8 }}>{step.message}</span>
                  )
                ) : null}
                {step.duration_ms ? <span style={{ color: token.colorTextQuaternary, marginLeft: 6 }}>({step.duration_ms}ms)</span> : null}
              </div>
            ))}

            {opState.resultMsg && !opState.runningOpKey ? (
              <div
                style={{
                  marginTop: 8,
                  padding: '8px 10px',
                  borderRadius: 6,
                  fontSize: 12,
                  background: opState.resultSuccess
                    ? token.colorSuccessBg
                    : isCancelled
                      ? token.colorFillAlter
                      : token.colorErrorBg,
                  border: `1px solid ${
                    opState.resultSuccess
                      ? token.colorSuccessBorder
                      : isCancelled
                        ? token.colorBorderSecondary
                        : token.colorErrorBorder
                  }`,
                }}
              >
                <Flex align="center" gap={6} wrap>
                  {!opState.resultSuccess && errorBadge ? (
                    <Tag
                      color={isCancelled ? 'default' : needsManual ? 'orange' : 'error'}
                      icon={isCancelled ? <StopOutlined /> : undefined}
                      style={{ margin: 0 }}
                    >
                      {errorBadge}
                    </Tag>
                  ) : null}
                  <span>{opState.resultMsg}</span>
                </Flex>
                {!opState.resultSuccess && !isCancelled && currentUrl ? (
                  <div
                    style={{
                      marginTop: 4,
                      fontSize: 11,
                      color: token.colorTextTertiary,
                      wordBreak: 'break-all',
                    }}
                  >
                    当前页面：{currentUrl}
                  </div>
                ) : null}
                {showFailureActions && account ? (
                  <Space size={8} wrap style={{ marginTop: 8 }}>
                    {onOpenRemoteDesktop ? (
                      <Button
                        size="small"
                        type={needsManual ? 'primary' : 'default'}
                        icon={<DesktopOutlined />}
                        onClick={() => onOpenRemoteDesktop(account, opState.resultMsg)}
                      >
                        打开远程桌面 (noVNC)
                      </Button>
                    ) : null}
                    {showResumeLoginAction && onResumeLogin ? (
                      <Button
                        size="small"
                        icon={<PlayCircleOutlined />}
                        onClick={() =>
                          onResumeLogin(account.id, {
                            accountId: account.id,
                            email: account.email,
                            resumeAction: effectiveResumeAction,
                          })
                        }
                      >
                        {resolveShortResumeLabel(effectiveResumeAction, needsManual)}
                      </Button>
                    ) : null}
                  </Space>
                ) : null}
              </div>
            ) : null}
          </>
        ) : (
          <Flex justify="center" align="center" style={{ height: '100%' }}>
            <Text type="secondary" style={{ color: '#d9d9d9' }}>暂无日志</Text>
          </Flex>
        )}
      </div>
    </div>
  )
}
