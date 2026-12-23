import type { KeyboardEvent, MouseEvent } from 'react'
import { Tooltip, Typography, theme as antTheme } from 'antd'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  LoadingOutlined,
  StopOutlined,
} from '@ant-design/icons'

import type { AccountOpState, StepMsg } from '@/types/automation'
import {
  summarizeAccountOpState,
  summarizeStepLine,
  type AccountOpProgressSummary,
} from './opProgress'

const { Text } = Typography

interface AccountOperationProgressProps {
  opState: AccountOpState | null | undefined
  onOpenLog?: () => void
}

function StepStatusMark({ step }: { step: StepMsg }) {
  const mark =
    step.status === 'ok' ? '✓' : step.status === 'fail' ? '✗' : step.status === 'skip' ? '⊘' : '…'
  const color =
    step.status === 'fail'
      ? '#ff4d4f'
      : step.status === 'ok'
        ? '#52c41a'
        : step.status === 'skip'
          ? '#faad14'
          : '#8c8c8c'
  return (
    <span style={{ color, marginRight: 4, flexShrink: 0 }} aria-hidden>
      {mark}
    </span>
  )
}

function ProgressTooltipContent({
  opState,
  summary,
}: {
  opState: AccountOpState
  summary: AccountOpProgressSummary
}) {
  // 只展示最近若干步，避免超长步骤列表把 tooltip 撑爆
  const steps = opState.steps.slice(-10)
  return (
    <div style={{ maxWidth: 360 }}>
      <div style={{ fontWeight: 600, marginBottom: steps.length > 0 ? 6 : 0 }}>
        {summary.headline}
        {summary.phase === 'running' && summary.detail ? ` · ${summary.detail}` : ''}
      </div>
      {steps.map((step, index) => (
        <div
          key={`${step.step ?? index}-${step.name ?? ''}`}
          style={{
            display: 'flex',
            alignItems: 'flex-start',
            fontSize: 12,
            lineHeight: '18px',
            wordBreak: 'break-word',
          }}
        >
          <StepStatusMark step={step} />
          <span>{summarizeStepLine(step) || step.name || '-'}</span>
        </div>
      ))}
      {opState.resultMsg && !opState.runningOpKey && summary.phase !== 'success' ? (
        <div style={{ marginTop: 6, fontSize: 12 }}>{opState.resultMsg}</div>
      ) : null}
      <div style={{ marginTop: 6, fontSize: 11, opacity: 0.65 }}>点击查看完整进展</div>
    </div>
  )
}

/**
 * 账号管理表格「进展」列：实时展示当前自动化操作（登录 / 改美区 / 共享 Google One 等）
 * 的状态和当前步骤；hover 查看步骤摘要，点击打开完整日志抽屉。
 */
export function AccountOperationProgress({
  opState,
  onOpenLog,
}: AccountOperationProgressProps) {
  const { token } = antTheme.useToken()
  const summary = summarizeAccountOpState(opState)

  if (!opState || !summary || summary.phase === 'idle') {
    return <Text type="secondary" style={{ fontSize: 12 }}>-</Text>
  }

  const iconColor =
    summary.phase === 'failed'
      ? '#ff4d4f'
      : summary.phase === 'success'
        ? '#52c41a'
        : summary.phase === 'queued'
          ? '#faad14'
          : summary.phase === 'running'
            ? '#1677ff'
            : '#8c8c8c'

  const icon =
    summary.phase === 'success' ? (
      <CheckCircleOutlined style={{ color: iconColor, fontSize: 12 }} />
    ) : summary.phase === 'failed' ? (
      <CloseCircleOutlined style={{ color: iconColor, fontSize: 12 }} />
    ) : summary.phase === 'queued' ? (
      <ClockCircleOutlined style={{ color: iconColor, fontSize: 12 }} />
    ) : summary.phase === 'running' || summary.phase === 'cancelling' ? (
      <LoadingOutlined spin style={{ color: iconColor, fontSize: 12 }} />
    ) : (
      <StopOutlined style={{ color: iconColor, fontSize: 12 }} />
    )

  const clickable = Boolean(onOpenLog)
  const handleClick = (event: MouseEvent) => {
    event.stopPropagation()
    onOpenLog?.()
  }
  const handleKeyDown = (event: KeyboardEvent) => {
    if (!clickable) return
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      onOpenLog?.()
    }
  }

  return (
    <Tooltip
      title={<ProgressTooltipContent opState={opState} summary={summary} />}
      placement="topLeft"
    >
      <div
        role={clickable ? 'button' : undefined}
        tabIndex={clickable ? 0 : undefined}
        aria-label={`${summary.headline}${summary.detail ? `：${summary.detail}` : ''}（点击查看完整进展）`}
        onClick={clickable ? handleClick : undefined}
        onKeyDown={clickable ? handleKeyDown : undefined}
        style={{
          display: 'flex',
          flexDirection: 'column',
          gap: 2,
          minWidth: 0,
          maxWidth: '100%',
          cursor: clickable ? 'pointer' : undefined,
          outline: 'none',
          lineHeight: 1.35,
        }}
      >
        <span
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            gap: 4,
            fontSize: 12,
            color:
              summary.phase === 'failed'
                ? '#ff4d4f'
                : summary.phase === 'success'
                  ? '#52c41a'
                  : token.colorText,
          }}
        >
          {icon}
          <span style={{ fontWeight: 500, whiteSpace: 'nowrap' }}>{summary.headline}</span>
          {summary.phase === 'running' && summary.stepCount > 0 ? (
            <span style={{ fontSize: 11, color: token.colorTextTertiary }}>
              · 第{summary.stepCount}步
            </span>
          ) : null}
        </span>
        {summary.detail ? (
          <span
            style={{
              fontSize: 11,
              color: token.colorTextTertiary,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              maxWidth: '100%',
            }}
          >
            {summary.detail}
          </span>
        ) : null}
      </div>
    </Tooltip>
  )
}
