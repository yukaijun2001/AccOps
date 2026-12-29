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
import { useEffect, useRef, useState } from 'react'

import {
  focusBrowser,
  getAccountBrowserPageState,
  getBrowserPageState,
  type BrowserPageState,
} from '@/api/browser'
import {
  createVncSession,
  normalizeVncSessionMode,
  resolveVncStreamUrl,
  resolveVncViewerUrl,
  type VncSessionMode,
} from '@/api/vnc'
import { getErrorMessage } from '@/utils/http'

import {
  getPageStateStageTone,
  resolveEffectiveResumeAction,
  resolveRemoteDesktopResumeLabel,
  type RemoteDesktopTarget,
} from '../remoteDesktop'
import {
  canFocusNativeProfile,
  resolveNativeFocusProfile,
} from '../remoteDesktopSession'
import {
  CdpBrowserViewer,
  type CdpBrowserViewerHandle,
} from './CdpBrowserViewer'
import {
  GuideFormCard,
} from './GuideFormCard'
import { isGuideFormActionable } from './guideForm'
import './RemoteDesktopModal.css'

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
  mode: VncSessionMode
  viewerUrl: string
  streamUrl: string
  streamToken: string
  sessionId: string
  error: string
  focused: boolean
  profileId: number | null
  iframeNonce: number
  cdpGeneration: number
}

const INITIAL_SESSION: VncSessionState = {
  requestKey: null,
  mode: 'docker',
  viewerUrl: '',
  streamUrl: '',
  streamToken: '',
  sessionId: '',
  error: '',
  focused: false,
  profileId: null,
  iframeNonce: 0,
  cdpGeneration: 0,
}

const PAGE_STATE_POLL_INTERVAL_MS = 2000

interface PageStateSnapshot {
  key: string
  state: BrowserPageState
}

type CdpViewerState = 'connecting' | 'streaming' | 'disconnected' | 'error'

export function RemoteDesktopModal({
  open,
  target,
  onClose,
  onResumeLogin,
  resumeDisabled = false,
}: RemoteDesktopModalProps) {
  const { token } = antTheme.useToken()
  const cdpViewerRef = useRef<CdpBrowserViewerHandle>(null)
  const [reloadTick, setReloadTick] = useState(0)
  const [session, setSession] = useState<VncSessionState>(INITIAL_SESSION)
  const [pageStateSnapshot, setPageStateSnapshot] = useState<PageStateSnapshot | null>(null)
  const [resuming, setResuming] = useState(false)
  const [focusing, setFocusing] = useState(false)
  const [focusFeedback, setFocusFeedback] = useState<{
    requestKey: string
    text: string
    tone: 'success' | 'info' | 'warning'
  } | null>(null)
  const [cdpViewerState, setCdpViewerState] = useState<CdpViewerState>('connecting')
  const [pageStateRefreshTick, setPageStateRefreshTick] = useState(0)

  const targetAccountId = target?.accountId ?? null
  const targetProfileId = target?.profileId ?? null
  const pageStateKey = `${targetAccountId ?? 'none'}:${targetProfileId ?? 'none'}`
  const requestKey = `${targetAccountId ?? 'all'}:${targetProfileId ?? 'auto'}:${reloadTick}`
  const loading = open && session.requestKey !== requestKey
  const activeSession = session.requestKey === requestKey ? session : null
  const viewerUrl = activeSession?.viewerUrl ?? ''
  const streamUrl = activeSession?.streamUrl ?? ''
  const streamToken = activeSession?.streamToken ?? ''
  const sessionId = activeSession?.sessionId ?? ''
  const nativeMode = activeSession?.mode === 'native'
  const cdpMode = activeSession?.mode === 'cdp'
  const error = activeSession?.error ?? ''
  const activeFocusFeedback =
    focusFeedback?.requestKey === requestKey ? focusFeedback : null
  const resolvedProfileId = resolveNativeFocusProfile(
    session.requestKey === requestKey ? session.profileId : null,
    targetProfileId,
  )
  const guideProfileId = resolvedProfileId ?? pageStateSnapshot?.state.profile_id ?? null
  const canFocusNative = nativeMode && canFocusNativeProfile(resolvedProfileId)
  const pageState =
    open && pageStateSnapshot?.key === pageStateKey ? pageStateSnapshot.state : null
  const guideForm = pageState?.guide_form
  const showGuideForm =
    open
    && !loading
    && !error
    && !resuming
    && guideProfileId !== null
    && isGuideFormActionable(guideForm)

  useEffect(() => {
    if (!open) {
      setSession(INITIAL_SESSION)
      setPageStateSnapshot(null)
      setFocusFeedback(null)
      setCdpViewerState('connecting')
      setPageStateRefreshTick(0)
      return
    }

    let active = true
    void createVncSession({
      account_id: targetAccountId ?? undefined,
      profile_id: targetProfileId ?? undefined,
    })
      .then(({ data }) => {
        if (!active) return
        const mode = normalizeVncSessionMode(data.mode, data.viewer_url)
        const streamUrl = resolveVncStreamUrl(data.stream_url ?? '')
        const streamToken = data.stream_token?.trim() ?? ''
        const sessionId = data.session_id?.trim() ?? ''
        const missingCdpFields = mode === 'cdp' && (!streamUrl || !streamToken || !sessionId)
        setSession((previous) => ({
          requestKey,
          mode,
          viewerUrl: resolveVncViewerUrl(data.viewer_url),
          streamUrl,
          streamToken,
          sessionId,
          error: missingCdpFields ? '桌面画面会话缺少连接参数，请刷新后重试。' : '',
          focused: Boolean(data.focused),
          profileId: resolveNativeFocusProfile(data.profile_id, targetProfileId),
          iframeNonce: previous.iframeNonce + 1,
          cdpGeneration:
            mode === 'cdp' ? previous.cdpGeneration + 1 : previous.cdpGeneration,
        }))
        setCdpViewerState('connecting')
      })
      .catch((err: unknown) => {
        if (!active) return
        setSession((previous) => ({
          requestKey,
          mode: previous.mode,
          viewerUrl: '',
          streamUrl: '',
          streamToken: '',
          sessionId: '',
          error: getErrorMessage(err, '无法打开人工验证浏览器'),
          focused: false,
          profileId: null,
          iframeNonce: previous.iframeNonce,
          cdpGeneration:
            previous.mode === 'cdp'
              ? previous.cdpGeneration + 1
              : previous.cdpGeneration,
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
  }, [open, pageStateKey, pageStateRefreshTick, targetAccountId, targetProfileId])

  const handleRefresh = () => {
    setReloadTick((previous) => previous + 1)
  }

  const handleFocusNative = async () => {
    if (!nativeMode || focusing || loading) return
    if (!canFocusNativeProfile(resolvedProfileId)) {
      setFocusFeedback({
        requestKey,
        text: '当前没有可聚焦的本机验证浏览器，请重新打开目标账号的浏览器或重试当前操作。',
        tone: 'warning',
      })
      return
    }
    setFocusing(true)
    setFocusFeedback(null)
    try {
      const { data } = await focusBrowser(resolvedProfileId)
      setSession((previous) => (
        previous.requestKey === requestKey
          ? { ...previous, focused: Boolean(data.focused) }
          : previous
      ))
      setFocusFeedback({
        requestKey,
        text: data.focused
          ? '已将本机验证浏览器切换到前台。'
          : '聚焦请求已发送，但系统未确认窗口位于前台，请从 Dock 中切换到自动化 Chrome。',
        tone: data.focused ? 'success' : 'info',
      })
    } catch (err: unknown) {
      setFocusFeedback({
        requestKey,
        text: getErrorMessage(err, '无法聚焦本机验证浏览器，请从 Dock 中切换到自动化 Chrome。'),
        tone: 'warning',
      })
    } finally {
      setFocusing(false)
    }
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
      // 先收到服务端 released 回执并关闭人工画面，再交出自动化控制权；
      // 避免 React 尚未提交 active=false 时两条输入链路并发执行。
      await cdpViewerRef.current?.disconnect()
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
      keyboard={!cdpMode}
      focusable={cdpMode ? { trap: false } : undefined}
      title={
        <Flex align="center" gap={8} wrap>
          <DesktopOutlined style={{ color: '#1677ff' }} />
          <span>
            {cdpMode
              ? '人工验证浏览器 · 客户端画面'
              : nativeMode
                ? '人工验证浏览器'
                : '远程桌面 (noVNC)'}
          </span>
          {target?.email ? (
            <Tag color="blue" style={{ margin: 0 }}>{target.email}</Tag>
          ) : null}
          {nativeMode && session.requestKey === requestKey && session.focused ? (
            <Tag color="green" style={{ margin: 0 }}>已置顶目标窗口</Tag>
          ) : null}
          {cdpMode && !loading && !error ? (
            <Tag
              color={
                cdpViewerState === 'streaming'
                  ? 'green'
                  : cdpViewerState === 'connecting'
                    ? 'blue'
                    : 'orange'
              }
              style={{ margin: 0 }}
            >
              {cdpViewerState === 'streaming'
                ? '画面已连接'
                : cdpViewerState === 'connecting'
                  ? '正在连接画面'
                  : cdpViewerState === 'disconnected'
                    ? '画面已断开'
                    : '画面异常'}
            </Tag>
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
                  ? cdpMode
                    ? `请直接在下方客户端画面中完成人机验证或确认提示，完成后点击右侧「${resumeLabel}」即可从当前步骤续跑。`
                    : nativeMode
                      ? `请切换到本机自动化 Chrome 窗口完成人机验证或确认提示，完成后点击右侧「${resumeLabel}」即可从当前步骤续跑。`
                      : `请在下方桌面中手动完成人机验证或确认提示，完成后点击右侧「${resumeLabel}」即可从当前步骤续跑。`
                  : cdpMode
                    ? '正在实时显示独立的 AccOps 验证浏览器画面，可直接在下方点击、输入和滚动。'
                    : nativeMode
                      ? '人工验证使用本机自动化 Chrome 窗口；需要时点击“聚焦验证浏览器”将其切回前台。'
                      : '正在实时查看容器虚拟桌面，可直接点击浏览器窗口进行操作。'}
            </Text>
          )}
        </div>
        <Space size={8} wrap>
          <Tooltip
            title={
              cdpMode
                ? '断开当前画面并重新签发一次性会话令牌'
                : nativeMode
                  ? '重新识别验证浏览器状态，并再次将其切到前台'
                  : '重新签发短期会话并刷新画面'
            }
          >
            <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={handleRefresh}>
              {cdpMode ? '刷新连接' : nativeMode ? '重新检测' : '刷新重连'}
            </Button>
          </Tooltip>
          {cdpMode ? null : nativeMode ? (
            <Tooltip
              title={canFocusNative
                ? '将本机自动化 Chrome 验证窗口切换至前台'
                : '当前没有可聚焦的验证浏览器'}
            >
              <Button
                size="small"
                icon={<DesktopOutlined />}
                loading={focusing}
                disabled={loading || !canFocusNative}
                onClick={() => {
                  void handleFocusNative()
                }}
              >
                聚焦验证浏览器
              </Button>
            </Tooltip>
          ) : (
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
          )}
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
        className="remote-desktop-stage"
        data-guide-form={showGuideForm ? 'true' : undefined}
        style={{
          height: '74vh',
          minHeight: 460,
          borderRadius: 8,
          overflow: 'hidden',
          background: '#141414',
          border: `1px solid ${token.colorBorderSecondary}`,
        }}
      >
        <div className="remote-desktop-surface">
          {loading ? (
            <Flex vertical align="center" gap={12}>
              <Spin size="large" />
              <Text style={{ color: '#d9d9d9', fontSize: 13 }}>正在准备人工验证窗口...</Text>
            </Flex>
          ) : error ? (
            <div style={{ maxWidth: 520, padding: 24 }}>
              <Alert
                type="warning"
                showIcon
                title="人工验证窗口暂不可用"
                description={error}
                action={
                  <Button size="small" onClick={handleRefresh}>
                    重试
                  </Button>
                }
              />
            </div>
          ) : cdpMode ? (
            <CdpBrowserViewer
              ref={cdpViewerRef}
              key={`${requestKey}:${sessionId}:${session.cdpGeneration}`}
              streamUrl={streamUrl}
              streamToken={streamToken}
              sessionId={sessionId}
              active={open && !loading && !error && !resuming}
              onStateChange={(state) => {
                if (activeSession?.sessionId === sessionId) {
                  setCdpViewerState(state)
                }
              }}
              onRetry={handleRefresh}
            />
          ) : nativeMode ? (
            <Flex
              vertical
              align="center"
              justify="center"
              gap={16}
              style={{ width: '100%', height: '100%', padding: 32, textAlign: 'center' }}
            >
              <div
                style={{
                  width: 88,
                  height: 88,
                  borderRadius: 24,
                  display: 'grid',
                  placeItems: 'center',
                  color: token.colorPrimary,
                  background: token.colorPrimaryBg,
                  fontSize: 38,
                }}
              >
                <DesktopOutlined />
              </div>
              <div>
                <Typography.Title level={4} style={{ margin: 0 }}>
                  {session.focused ? '自动化 Chrome 已切换到前台' : '使用本机自动化 Chrome 完成验证'}
                </Typography.Title>
                <Text type="secondary" style={{ display: 'block', marginTop: 8 }}>
                  macOS 桌面版直接显示可见的 Chrome 验证窗口，不再通过容器 noVNC 转发画面。
                  完成验证后回到 AccOps 点击继续按钮即可。
                </Text>
              </div>
              {!canFocusNative ? (
                <Alert
                  type="warning"
                  showIcon
                  style={{ maxWidth: 560, textAlign: 'left' }}
                  title="当前没有可聚焦的验证浏览器"
                  description="请先打开目标账号对应的浏览器，或重新执行当前操作后再试。"
                />
              ) : (
                <Button
                  type="primary"
                  icon={<DesktopOutlined />}
                  loading={focusing}
                  onClick={() => {
                    void handleFocusNative()
                  }}
                >
                  再次聚焦验证浏览器
                </Button>
              )}
              {activeFocusFeedback ? (
                <Alert
                  type={activeFocusFeedback.tone}
                  showIcon
                  style={{ maxWidth: 560, textAlign: 'left' }}
                  title="窗口焦点"
                  description={activeFocusFeedback.text}
                />
              ) : null}
            </Flex>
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
        {showGuideForm && guideForm && guideProfileId !== null ? (
          <aside className="remote-desktop-guide">
            <GuideFormCard
              key={guideForm.step_key}
              profileId={guideProfileId}
              form={guideForm}
              onSubmitted={() => {
                setPageStateRefreshTick((previous) => previous + 1)
              }}
            />
          </aside>
        ) : null}
      </div>
    </Modal>
  )
}
