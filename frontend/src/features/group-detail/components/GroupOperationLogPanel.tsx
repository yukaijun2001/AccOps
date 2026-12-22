import { Button, Flex, Space, Tag, Tooltip, Typography } from 'antd'
import { theme as antTheme } from 'antd'
import { DesktopOutlined, GoogleOutlined, LoadingOutlined, PlayCircleOutlined } from '@ant-design/icons'

import type { Account } from '@/types'
import {
  formatAutomationErrorBadge,
  needsManualDesktopIntervention,
  type AccountOpState,
} from '@/types/automation'

const { Text } = Typography

interface GroupOperationLogPanelProps {
  account: Account | null
  opState: AccountOpState | null
  isBrowserRunning?: boolean
  onOpenRemoteDesktop?: (account: Account, hint?: string) => void
  onResumeLogin?: (accountId: number) => void
}

export function GroupOperationLogPanel({
  account,
  opState,
  isBrowserRunning = false,
  onOpenRemoteDesktop,
  onResumeLogin,
}: GroupOperationLogPanelProps) {
  const { token } = antTheme.useToken()
  const needsManual = needsManualDesktopIntervention(opState)
  const errorBadge = formatAutomationErrorBadge(opState?.resultErrorCode)
  const currentUrl =
    typeof opState?.resultExtra?.current_url === 'string'
      ? opState.resultExtra.current_url
      : ''
  const showFailureActions =
    Boolean(account) &&
    Boolean(opState) &&
    !opState?.runningOpKey &&
    opState?.resultSuccess === false &&
    (needsManual || isBrowserRunning)
  const showResumeLoginAction =
    Boolean(onResumeLogin) &&
    isBrowserRunning &&
    (needsManual ||
      opState?.lastOpKey === 'login' ||
      opState?.resultErrorCode === 'cookies_expired')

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
              {opState?.runningOpKey ? <Tag color="processing" style={{ margin: 0 }}>{opState.runningOpKey}</Tag> : null}
            </Flex>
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
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>点击左侧卡片查看日志</Text>
        )}
      </div>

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
                <LoadingOutlined style={{ color: '#1677ff', fontSize: 12 }} />
                <Text type="secondary" style={{ fontSize: 12 }}>等待执行...</Text>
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
                  background: opState.resultSuccess ? token.colorSuccessBg : token.colorErrorBg,
                  border: `1px solid ${opState.resultSuccess ? token.colorSuccessBorder : token.colorErrorBorder}`,
                }}
              >
                <Flex align="center" gap={6} wrap>
                  {!opState.resultSuccess && errorBadge ? (
                    <Tag color={needsManual ? 'orange' : 'error'} style={{ margin: 0 }}>
                      {errorBadge}
                    </Tag>
                  ) : null}
                  <span>{opState.resultMsg}</span>
                </Flex>
                {!opState.resultSuccess && currentUrl ? (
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
                        onClick={() => onResumeLogin(account.id)}
                      >
                        {needsManual ? '继续登录' : '重试登录'}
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
