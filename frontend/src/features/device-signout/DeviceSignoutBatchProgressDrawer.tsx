import {
  Alert,
  Button,
  Drawer,
  Empty,
  Flex,
  Progress,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  theme as antTheme,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  CheckCircleOutlined,
  ClockCircleOutlined,
  CloseCircleOutlined,
  DesktopOutlined,
  LoadingOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  StopOutlined,
} from '@ant-design/icons'
import { useMemo, useState } from 'react'

import type {
  DeviceSignoutBatchItem,
  DeviceSignoutBatchSnapshot,
} from '@/api/automation'
import { formatAutomationErrorBadge } from '@/types/automation'

const { Text } = Typography

interface DeviceSignoutBatchProgressDrawerProps {
  open: boolean
  batch: DeviceSignoutBatchSnapshot | null
  cancelling?: boolean
  retrying?: boolean
  readyToResume?: Set<number>
  onClose: () => void
  onCancelBatch: (batchId: string) => void
  onRetryFailed: (items: DeviceSignoutBatchItem[]) => void
  onOpenRemoteDesktop: (item: DeviceSignoutBatchItem) => void
}

function renderBatchStatusTag(status: DeviceSignoutBatchSnapshot['status']) {
  switch (status) {
    case 'running':
      return <Tag color="processing" icon={<LoadingOutlined />} style={{ margin: 0 }}>执行中</Tag>
    case 'completed':
      return <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>全部完成</Tag>
    case 'partial':
      return <Tag color="warning" style={{ margin: 0 }}>部分成功</Tag>
    case 'cancelled':
      return <Tag color="default" icon={<StopOutlined />} style={{ margin: 0 }}>已取消</Tag>
    default:
      return <Tag color="error" icon={<CloseCircleOutlined />} style={{ margin: 0 }}>执行失败</Tag>
  }
}

function renderItemStatusTag(status: DeviceSignoutBatchItem['status']) {
  switch (status) {
    case 'running':
      return <Tag color="processing" icon={<LoadingOutlined />} style={{ margin: 0 }}>登出中</Tag>
    case 'success':
      return <Tag color="success" icon={<CheckCircleOutlined />} style={{ margin: 0 }}>成功</Tag>
    case 'failed':
      return <Tag color="error" icon={<CloseCircleOutlined />} style={{ margin: 0 }}>失败</Tag>
    case 'cancelled':
      return <Tag color="default" icon={<StopOutlined />} style={{ margin: 0 }}>已取消</Tag>
    default:
      return <Tag color="default" icon={<ClockCircleOutlined />} style={{ margin: 0 }}>等待中</Tag>
  }
}

export function DeviceSignoutBatchProgressDrawer({
  open,
  batch,
  cancelling = false,
  retrying = false,
  readyToResume,
  onClose,
  onCancelBatch,
  onRetryFailed,
  onOpenRemoteDesktop,
}: DeviceSignoutBatchProgressDrawerProps) {
  const { token } = antTheme.useToken()
  const [selectedAccountId, setSelectedAccountId] = useState<number | null>(null)

  const activeLogItem = useMemo<DeviceSignoutBatchItem | null>(() => {
    if (!batch || batch.items.length === 0) return null
    if (selectedAccountId !== null) {
      const found = batch.items.find((item) => item.account_id === selectedAccountId)
      if (found) return found
    }
    if (batch.active_account_id !== null) {
      const running = batch.items.find((item) => item.account_id === batch.active_account_id)
      if (running) return running
    }
    return batch.items[batch.items.length - 1] ?? null
  }, [batch, selectedAccountId])

  const failedItems = useMemo(
    () => (batch?.items ?? []).filter((item) => item.status === 'failed'),
    [batch?.items],
  )
  const manualItems = useMemo(
    () => (batch?.items ?? []).filter((item) => item.status === 'failed' && item.needs_manual),
    [batch?.items],
  )
  const readyManualCount = manualItems.filter((item) => readyToResume?.has(item.account_id)).length
  const pendingManualCount = manualItems.length - readyManualCount
  const percent = batch && batch.total > 0
    ? Math.round((batch.completed_count / batch.total) * 100)
    : 0

  const columns: ColumnsType<DeviceSignoutBatchItem> = [
    {
      title: '账号',
      dataIndex: 'email',
      key: 'email',
      width: 220,
      ellipsis: true,
      render: (email: string) => (
        <Text style={{ fontSize: 12.5 }} ellipsis title={email}>{email}</Text>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 92,
      render: (status: DeviceSignoutBatchItem['status']) => renderItemStatusTag(status),
    },
    {
      title: '结果 / 操作',
      key: 'detail',
      render: (_, record) => {
        const badge = formatAutomationErrorBadge(record.error_code)
        const latestStep = record.steps.length > 0 ? record.steps[record.steps.length - 1] : null
        const needsManual = record.status === 'failed' && record.needs_manual
        const isReady = readyToResume?.has(record.account_id) ?? false
        const canOpenManual = needsManual && record.browser_running
        const canRelaunchManual = needsManual && !record.browser_running
        const canRetry = record.status === 'failed' || record.status === 'cancelled'
        const stepText = record.status === 'running'
          ? latestStep
            ? `${latestStep.name}${latestStep.message ? `：${latestStep.message}` : ''}`
            : '正在准备...'
          : record.message || (record.status === 'pending' ? '排队等待中' : '')
        return (
          <Flex vertical gap={6}>
            <Flex align="center" gap={6} wrap>
              {(record.status === 'failed' || record.status === 'skipped') && badge ? (
                <Tag
                  color={record.status === 'skipped' ? 'gold' : record.needs_manual ? 'orange' : 'error'}
                  style={{ margin: 0, fontSize: 11 }}
                >
                  {badge}
                </Tag>
              ) : null}
              {needsManual ? (
                <Tag color={isReady ? 'blue' : 'orange'} style={{ margin: 0, fontSize: 11 }}>
                  {isReady ? '已就绪，可继续登出' : '需人工验证'}
                </Tag>
              ) : null}
              {record.status === 'success' ? (
                <Tag color="blue" style={{ margin: 0, fontSize: 11 }}>
                  已登出 {record.signed_out_count} 台
                </Tag>
              ) : null}
              {record.status === 'success' && record.current_session_kept ? (
                <Tag color="green" style={{ margin: 0, fontSize: 11 }}>当前会话保留</Tag>
              ) : null}
              <Text
                type={record.status === 'failed' ? 'danger' : record.status === 'skipped' ? 'warning' : 'secondary'}
                style={{ fontSize: 12 }}
              >
                {stepText}
              </Text>
            </Flex>
            {canOpenManual || canRelaunchManual || canRetry || record.browser_running ? (
              <Space size={6} wrap>
                {canOpenManual ? (
                  <Tooltip title={isReady
                    ? '当前页面已就绪；打开远程桌面后点击「我已完成验证，继续登出其他设备」'
                    : '打开远程桌面完成人机验证，再点击「我已完成验证，继续登出其他设备」'}>
                    <Button
                      size="small"
                      type="primary"
                      icon={<SafetyCertificateOutlined />}
                      onClick={(event) => {
                        event.stopPropagation()
                        onOpenRemoteDesktop(record)
                      }}
                    >
                      {isReady ? '继续登出' : '人工验证'}
                    </Button>
                  </Tooltip>
                ) : record.browser_running ? (
                  <Button
                    size="small"
                    icon={<DesktopOutlined />}
                    onClick={(event) => {
                      event.stopPropagation()
                      onOpenRemoteDesktop(record)
                    }}
                  >
                    远程桌面
                  </Button>
                ) : null}
                {canRelaunchManual ? (
                  <Button
                    size="small"
                    type="primary"
                    icon={<ReloadOutlined />}
                    loading={retrying}
                    onClick={(event) => {
                      event.stopPropagation()
                      onRetryFailed([record])
                    }}
                  >
                    重新打开验证
                  </Button>
                ) : null}
                {canRetry && !canRelaunchManual ? (
                  <Button
                    size="small"
                    icon={<ReloadOutlined />}
                    loading={retrying}
                    onClick={(event) => {
                      event.stopPropagation()
                      onRetryFailed([record])
                    }}
                  >
                    {record.status === 'cancelled' ? '重新执行' : '重试'}
                  </Button>
                ) : null}
              </Space>
            ) : null}
          </Flex>
        )
      },
    },
  ]

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={760}
      title={
        <Flex align="center" gap={8} wrap>
          <span>批量登出设备进度与结果</span>
          {batch ? renderBatchStatusTag(batch.status) : null}
        </Flex>
      }
      extra={
        batch?.status === 'running' ? (
          <Button
            danger
            size="small"
            icon={<StopOutlined />}
            loading={cancelling}
            onClick={() => onCancelBatch(batch.batch_id)}
          >
            停止任务
          </Button>
        ) : null
      }
    >
      {!batch ? (
        <Empty description="暂无批量登出任务记录" style={{ marginTop: 80 }} />
      ) : (
        <Flex vertical gap={14} style={{ height: '100%' }}>
          <div
            style={{
              padding: '12px 14px',
              borderRadius: 8,
              background: token.colorFillAlter,
              border: `1px solid ${token.colorBorderSecondary}`,
            }}
          >
            <Flex justify="space-between" align="center" wrap gap={8} style={{ marginBottom: 6 }}>
              <Space size={12} wrap>
                <Text strong>进度 {batch.completed_count} / {batch.total}</Text>
                <Tag color="success" style={{ margin: 0 }}>成功 {batch.success_count}</Tag>
                {batch.status === 'running' && batch.running_count > 0 ? (
                  <Tag color="processing" style={{ margin: 0 }}>并行执行中 {batch.running_count}</Tag>
                ) : null}
                {batch.failed_count > 0 ? (
                  <Tag color="error" style={{ margin: 0 }}>失败 {batch.failed_count}</Tag>
                ) : null}
                {batch.cancelled_count > 0 ? (
                  <Tag color="default" style={{ margin: 0 }}>已取消 {batch.cancelled_count}</Tag>
                ) : null}
                {batch.skipped_count > 0 ? (
                  <Tag color="gold" style={{ margin: 0 }}>废弃号 {batch.skipped_count}</Tag>
                ) : null}
              </Space>
              <Text type="secondary" style={{ fontSize: 12 }}>
                关闭此面板不会中断后台执行，刷新页面后可继续查看
              </Text>
            </Flex>
            <Progress
              percent={percent}
              status={
                batch.status === 'running'
                  ? 'active'
                  : batch.failed_count > 0 && batch.success_count === 0
                    ? 'exception'
                    : batch.status === 'completed'
                      ? 'success'
                      : 'normal'
              }
              size="small"
            />
          </div>

          {manualItems.length > 0 ? (
            <Alert
              type="warning"
              showIcon
              title={pendingManualCount > 0
                ? `${pendingManualCount} 个账号仍需人工验证${readyManualCount > 0 ? `，${readyManualCount} 个账号已就绪可继续` : ''}`
                : `${readyManualCount} 个账号已登录就绪，可以继续执行`}
              description={
                <span>
                  {pendingManualCount > 0
                    ? '点击对应行的「人工验证」打开远程桌面，完成验证后点击「我已完成验证，继续登出其他设备」；已显示「已就绪」的账号可直接继续。'
                    : '点击对应行的「继续登出」打开远程桌面，再点击「我已完成验证，继续登出其他设备」即可从当前页面续跑。'}
                  {batch.status === 'running' ? ' 验证期间其他账号会继续并行执行，不会被打断。' : ''}
                </span>
              }
            />
          ) : null}

          {batch.status !== 'running' && failedItems.length > 0 ? (
            <Flex justify="flex-end">
              <Button
                size="small"
                type="primary"
                ghost
                icon={<ReloadOutlined />}
                loading={retrying}
                onClick={() => onRetryFailed(failedItems)}
              >
                重试全部失败 ({failedItems.length})
              </Button>
            </Flex>
          ) : null}

          <Table<DeviceSignoutBatchItem>
            size="small"
            rowKey="account_id"
            dataSource={batch.items}
            columns={columns}
            pagination={false}
            scroll={{ y: 300 }}
            onRow={(record) => ({
              onClick: () => setSelectedAccountId(record.account_id),
              style: {
                cursor: 'pointer',
                background: activeLogItem?.account_id === record.account_id
                  ? token.colorPrimaryBg
                  : undefined,
              },
            })}
          />

          <div
            style={{
              flex: 1,
              minHeight: 170,
              display: 'flex',
              flexDirection: 'column',
              border: `1px solid ${token.colorBorderSecondary}`,
              borderRadius: 8,
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                padding: '8px 10px',
                background: token.colorFillAlter,
                borderBottom: `1px solid ${token.colorBorderSecondary}`,
              }}
            >
              <Text strong>
                {activeLogItem ? `${activeLogItem.email} · 执行步骤` : '执行步骤'}
              </Text>
            </div>
            <div style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: 10 }}>
              {activeLogItem?.steps.length ? (
                <Flex vertical gap={8}>
                  {activeLogItem.steps.map((step, index) => (
                    <Flex key={`${step.step ?? index}-${index}`} align="flex-start" gap={8}>
                      {step.status === 'ok' ? (
                        <CheckCircleOutlined style={{ color: '#52c41a', marginTop: 2 }} />
                      ) : step.status === 'error' ? (
                        <CloseCircleOutlined style={{ color: '#ff4d4f', marginTop: 2 }} />
                      ) : (
                        <ClockCircleOutlined style={{ color: '#1677ff', marginTop: 2 }} />
                      )}
                      <div>
                        <Text strong style={{ fontSize: 12.5 }}>{step.name}</Text>
                        {step.message ? (
                          <>
                            {' '}
                            <Text type="secondary" style={{ fontSize: 12 }}>{step.message}</Text>
                          </>
                        ) : null}
                      </div>
                    </Flex>
                  ))}
                </Flex>
              ) : (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该账号暂无步骤记录" />
              )}
            </div>
          </div>
        </Flex>
      )}
    </Drawer>
  )
}
