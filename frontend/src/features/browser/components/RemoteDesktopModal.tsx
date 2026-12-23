import { Alert, Button, Flex, Modal, Space, Spin, Tag, Tooltip, Typography, theme as antTheme } from 'antd'
import {
  CheckCircleOutlined,
  DesktopOutlined,
  ExclamationCircleOutlined,
  ExportOutlined,
  PlayCircleOutlined,
  RadarChartOutlined,
  ReloadOutlined,
} from '@ant-design/icons'
import { useEffect, useState } from 'react'

import {
  getAccountBrowserPageState,
  getBrowserPageState,
  type BrowserPageState,
} from '@/api/browser'
import { createVncSession, resolveVncViewerUrl } from '@/api/vnc'
import { getErrorMessage } from '@/utils/http'

import {
  getPageStateStageTone,
  resolveEffectiveResumeAction,
  resolveRemoteDesktopResumeLabel,
  type RemoteDesktopTarget,
} from '../remoteDesktop'

export type { RemoteDesktopTarget }

const { Text } = Typography

interface RemoteDesktopModalProps {
  open: boolean
  target: RemoteDesktopTarget | null
  onClose: () => void
  onResumeLogin?: (accountId: number, target: RemoteDesktopTarget) => void | Promise<void>
  resumeDisabled?: boolean
}

interface VncSessionState {
  requestKey: string | null
  viewerUrl: string
  error: string
  focused: boolean
  iframeNonce: number
}

const INITIAL_SESSION: VncSessionState = {
  requestKey: null,
  viewerUrl: '',
  error: '',
  focused: false,
  iframeNonce: 0,
}

const PAGE_STATE_POLL_INTERVAL_MS = 2000

interface PageStateSnapshot {
  key: string
  state: BrowserPageState
}

export function RemoteDesktopModal({
  open,
  target,
  onClose,
  onResumeLogin,
  resumeDisabled = false,
}: RemoteDesktopModalProps) {
  const { token } = antTheme.useToken()
  const [reloadTick, setReloadTick] = useState(0)
  const [session, setSession] = useState<VncSessionState>(INITIAL_SESSION)
  const [pageStateSnapshot, setPageStateSnapshot] = useState<PageStateSnapshot | null>(null)
  const [resuming, setResuming] = useState(false)

  const targetAccountId = target?.accountId ?? null
  const targetProfileId = target?.profileId ?? null
  const pageStateKey = `${targetAccountId ?? 'none'}:${targetProfileId ?? 'none'}`
  const requestKey = `${targetAccountId ?? 'all'}:${targetProfileId ?? 'auto'}:${reloadTick}`
  const loading = open && session.requestKey !== requestKey
  const viewerUrl = session.requestKey === requestKey ? session.viewerUrl : ''
  const error = session.requestKey === requestKey ? session.error : ''
  const pageState =
    open && pageStateSnapshot?.key === pageStateKey ? pageStateSnapshot.state : null

  useEffect(() => {
    if (!open) {
      return
    }

    let active = true
    void createVncSession({
      account_id: targetAccountId ?? undefined,
      profile_id: targetProfileId ?? undefined,
    })
      .then(({ data }) => {
        if (!active) return
        setSession((previous) => ({
          requestKey,
          viewerUrl: resolveVncViewerUrl(data.viewer_url),
          error: '',
          focused: Boolean(data.focused),
          iframeNonce: previous.iframeNonce + 1,
        }))
      })
      .catch((err: unknown) => {
        if (!active) return
        setSession((previous) => ({
          requestKey,
          viewerUrl: '',
          error: getErrorMessage(err, '无法连接容器远程桌面 (noVNC)'),
          focused: false,
          iframeNonce: previous.iframeNonce,
        }))
      })

    return () => {
      active = false
    }
  }, [open, requestKey, targetAccountId, targetProfileId])

  useEffect(() => {
    if (!open || (targetProfileId === null && targetAccountId === null)) {
      return
    }

    let active = true
    let inFlight = false

    const poll = async () => {
      if (!active || inFlight) return
      if (typeof document !== 'undefined' && document.hidden) return
      inFlight = true
      try {
        const { data } =
          targetProfileId !== null
            ? await getBrowserPageState(targetProfileId)
            : await getAccountBrowserPageState(targetAccountId as number)
        if (!active) return
        setPageStateSnapshot({ key: pageStateKey, state: data })
      } catch {
        // 轮询页面识别失败不影响远程桌面画面展示
      } finally {
        inFlight = false
      }
    }

    void poll()
    const timer = window.setInterval(() => {
      void poll()
    }, PAGE_STATE_POLL_INTERVAL_MS)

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
    }
  }, [open, pageStateKey, targetAccountId, targetProfileId])

  const handleRefresh = () => {
    setReloadTick((previous) => previous + 1)
  }

  const handleOpenExternal = () => {
    if (!viewerUrl) return
    window.open(viewerUrl, '_blank', 'noopener,noreferrer')
  }

  const handleResume = async () => {
    if (targetAccountId === null || !target || !onResumeLogin || resuming) return
    const effectiveAction = resolveEffectiveResumeAction(target, pageState)
    const effectiveLabel = resolveRemoteDesktopResumeLabel(target, pageState)
    setResuming(true)
    try {
      await onResumeLogin(targetAccountId, {
        ...target,
        resumeAction: effectiveAction,
        resumeLabel: effectiveLabel,
      })
      onClose()
    } catch {
      // 失败提示由调用方展示，保持远程桌面打开方便继续处理
    } finally {
      setResuming(false)
    }
  }

  const canResume = targetAccountId !== null && Boolean(onResumeLogin)
  const resumeLabel = resolveRemoteDesktopResumeLabel(target, pageState)
  const stageTone = getPageStateStageTone(pageState)
  const stageTagColor =
    stageTone === 'warning'
      ? 'orange'
      : stageTone === 'success'
        ? 'green'
        : stageTone === 'processing'
          ? 'blue'
          : 'default'
  const statusBannerStyle =
    pageState?.running && stageTone === 'warning'
      ? {
          background: token.colorWarningBg,
          border: `1px solid ${token.colorWarningBorder}`,
        }
      : pageState?.running && stageTone === 'success'
        ? {
            background: token.colorSuccessBg,
            border: `1px solid ${token.colorSuccessBorder}`,
          }
        : {
            background: token.colorFillAlter,
            border: `1px solid ${token.colorBorderSecondary}`,
          }

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width="92vw"
      style={{ top: 20, maxWidth: 1360 }}
      destroyOnHidden
      title={
        <Flex align="center" gap={8} wrap>
          <DesktopOutlined style={{ color: '#1677ff' }} />
          <span>远程桌面 (noVNC)</span>
          {target?.email ? (
            <Tag color="blue" style={{ margin: 0 }}>{target.email}</Tag>
          ) : null}
          {session.requestKey === requestKey && session.focused ? (
            <Tag color="green" style={{ margin: 0 }}>已置顶目标窗口</Tag>
          ) : null}
          {pageState?.running ? (
            <>
              <Tag color="geekblue" icon={<RadarChartOutlined />} style={{ margin: 0 }}>
                {pageState.flow_label}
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
                {pageState.stage_label}
              </Tag>
              {pageState.tab_count > 1 ? (
                <Tag style={{ margin: 0 }}>{pageState.tab_count} 个标签页</Tag>
              ) : null}
            </>
          ) : null}
        </Flex>
      }
    >
      <Flex
        align="center"
        justify="space-between"
        gap={12}
        wrap
        style={{
          marginBottom: 10,
          padding: '8px 12px',
          borderRadius: 6,
          ...statusBannerStyle,
        }}
      >
        <div style={{ flex: 1, minWidth: 260 }}>
          {pageState?.running ? (
            <Flex vertical gap={2}>
              <Text strong={stageTone === 'success' || stageTone === 'warning'} style={{ fontSize: 12 }}>
                {pageState.summary}
              </Text>
              {pageState.active_url ? (
                <Tooltip title={pageState.active_title ? `${pageState.active_title} · ${pageState.active_url}` : pageState.active_url}>
                  <Text
                    type="secondary"
                    ellipsis
                    style={{ fontSize: 11, fontFamily: "'SF Mono', Consolas, monospace" }}
                  >
                    当前页面：{pageState.active_url}
                  </Text>
                </Tooltip>
              ) : null}
            </Flex>
          ) : (
            <Text style={{ fontSize: 12 }}>
              {target?.hint
                ? target.hint
                : canResume
                  ? `请在下方桌面中手动完成人机验证或确认提示，完成后点击右侧「${resumeLabel}」即可从当前步骤续跑。`
                  : '正在实时查看容器虚拟桌面，可直接点击浏览器窗口进行操作。'}
            </Text>
          )}
        </div>
        <Space size={8} wrap>
          <Tooltip title="重新签发短期会话并刷新画面">
            <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={handleRefresh}>
              刷新重连
            </Button>
          </Tooltip>
          <Tooltip title="在新标签页中全屏打开远程桌面">
            <Button
              size="small"
              icon={<ExportOutlined />}
              disabled={!viewerUrl || loading}
              onClick={handleOpenExternal}
            >
              新窗口打开
            </Button>
          </Tooltip>
          {canResume ? (
            <Button
              size="small"
              type="primary"
              icon={<PlayCircleOutlined />}
              loading={resuming}
              disabled={resumeDisabled || resuming}
              onClick={() => {
                void handleResume()
              }}
            >
              {resumeLabel}
            </Button>
          ) : null}
        </Space>
      </Flex>

      <div
        style={{
          height: '74vh',
          minHeight: 460,
          borderRadius: 8,
          overflow: 'hidden',
          background: '#141414',
          border: `1px solid ${token.colorBorderSecondary}`,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        {loading ? (
          <Flex vertical align="center" gap={12}>
            <Spin size="large" />
            <Text style={{ color: '#d9d9d9', fontSize: 13 }}>正在连接容器远程桌面...</Text>
          </Flex>
        ) : error ? (
          <div style={{ maxWidth: 520, padding: 24 }}>
            <Alert
              type="warning"
              showIcon
              title="远程桌面暂不可用"
              description={error}
              action={
                <Button size="small" onClick={handleRefresh}>
                  重试
                </Button>
              }
            />
          </div>
        ) : viewerUrl ? (
          <iframe
            key={session.iframeNonce}
            title="noVNC 远程桌面"
            src={viewerUrl}
            style={{ width: '100%', height: '100%', border: 0, display: 'block' }}
            allow="clipboard-read; clipboard-write"
          />
        ) : null}
      </div>
    </Modal>
  )
}
