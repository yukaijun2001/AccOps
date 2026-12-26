import { Button, Flex, Progress, Tag, Typography } from 'antd'
import {
  CheckCircleOutlined,
  CloseCircleOutlined,
  LoadingOutlined,
  LogoutOutlined,
  SafetyOutlined,
  StopOutlined,
} from '@ant-design/icons'

import type {
  DeviceSignoutBatchSnapshot,
  PasswordBatchSnapshot,
} from '@/api/automation'

import './BatchStatusIsland.css'

const { Text } = Typography

type BatchSnapshot = PasswordBatchSnapshot | DeviceSignoutBatchSnapshot
type BatchKind = 'password' | 'signout'

interface BatchStatusIslandProps {
  kind: BatchKind
  batch: BatchSnapshot
  onOpen: () => void
}

function statusCopy(status: BatchSnapshot['status']): string {
  switch (status) {
    case 'running': return '执行中'
    case 'completed': return '全部完成'
    case 'partial': return '部分完成'
    case 'cancelled': return '已取消'
    default: return '执行失败'
  }
}

function statusIcon(status: BatchSnapshot['status']) {
  switch (status) {
    case 'running': return <LoadingOutlined spin />
    case 'completed': return <CheckCircleOutlined />
    case 'partial': return <CloseCircleOutlined />
    case 'cancelled': return <StopOutlined />
    default: return <CloseCircleOutlined />
  }
}

export function BatchStatusIsland({ kind, batch, onOpen }: BatchStatusIslandProps) {
  const percent = batch.total > 0
    ? Math.min(100, Math.round((batch.completed_count / batch.total) * 100))
    : 0
  const manualCount = batch.items.filter((item) => item.status === 'failed' && item.needs_manual).length
  const running = batch.status === 'running'
  const accent = batch.status === 'completed'
    ? 'success'
    : batch.status === 'partial' || batch.status === 'failed'
      ? 'warning'
      : batch.status === 'cancelled'
        ? 'neutral'
        : 'running'
  const noun = kind === 'password' ? '改密' : '登出设备'
  const Icon = kind === 'password' ? SafetyOutlined : LogoutOutlined
  const actionLabel = running ? '查看进度' : '查看结果'

  return (
    <div
      className={`batch-status-island batch-status-island-${accent}`}
      data-batch-kind={kind}
      role="status"
      aria-live="polite"
      aria-label={`${noun}${statusCopy(batch.status)}，${batch.completed_count}/${batch.total}`}
    >
      <div className="batch-status-island-main">
        <span className="batch-status-island-icon" aria-hidden="true">
          <Icon />
        </span>
        <div className="batch-status-island-copy">
          <Flex align="center" gap={6} wrap>
            <Text strong>{noun}</Text>
            <Tag className="batch-status-island-tag" icon={statusIcon(batch.status)}>
              {statusCopy(batch.status)}
            </Tag>
          </Flex>
          <Text type="secondary" className="batch-status-island-count">
            {batch.completed_count} / {batch.total} 个账号
          </Text>
        </div>
      </div>
      <div className="batch-status-island-progress">
        <Progress
          percent={percent}
          showInfo={false}
          size="small"
          status={running ? 'active' : batch.status === 'failed' ? 'exception' : batch.status === 'completed' ? 'success' : 'normal'}
        />
        <Flex className="batch-status-island-stats" gap={8} wrap>
          <span className="batch-stat-success">成功 {batch.success_count}</span>
          {batch.failed_count > 0 ? <span className="batch-stat-failed">失败 {batch.failed_count}</span> : null}
          {manualCount > 0 ? <span className="batch-stat-manual">人工 {manualCount}</span> : null}
          {batch.running_count > 0 ? <span>进行中 {batch.running_count}</span> : null}
        </Flex>
      </div>
      <Button size="small" type={running ? 'primary' : 'default'} onClick={onOpen}>
        {actionLabel}
      </Button>
    </div>
  )
}

